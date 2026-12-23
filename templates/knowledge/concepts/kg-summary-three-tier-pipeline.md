---
title: KG-Summary Generation Pipeline — Backend Ladder
type: concept
tags: [orchestrator, kg, hooks, ollama, claude-code, summarization, low-level-implementation, cross-platform]
created: 2026-04-27T05:30:00Z
updated: 2026-12-23T12:00:00Z
status: active
---

# KG-Summary Generation Pipeline — Backend Ladder

Auto-generated descriptions (1-4 sentences) and summaries (1-2 sentences) of KG nodes, always shorter than the node, written to `knowledge/.node_formats.json` and consumed by KG retrieval clients (summarized retrieval tier + `hybrid_search` descriptions detail level). Triggered by a `PostToolUse` hook on `Edit/Write(knowledge/**/*.md)` and `store_knowledge_node` MCP calls.

## Backend selection (auto, in order)

1. **`claude` CLI on PATH** — best quality, requires CLI install (Max sub OAuth or API key). Gated by a smoke-test, not just `--version`, so an installed-but-unauthenticated CLI doesn't get picked. Since v0.2.112 it asks for Claude Sonnet (the `sonnet` alias) at medium effort.
2. **The cloud vendors (`kimi`, `zai`, `qwen`)** — the same models, in the same order, as the KG commit reviewer's fallbacks (`[fallback] gateway_rungs` in `vco_lib/kg_reviewer_config.toml`, the one table both read): Kimi K3.1 Pro, GLM-5.4, DeepSeek V4.1 Flash, at medium effort. Each is selectable only when its key resolves on this machine, through the model gateway's own vendor registry and key resolver, and the provider is not switched off in the launcher; otherwise it is skipped with a log line, never an error. A reply with no text, or cut at the token limit, is never stored: the item goes to the next backend.
3. **Local model server** (local, FREE; llama.cpp since v0.2.111, Ollama before — tier id `ollama`) at `http://localhost:11435` — the machine's ONE generation model (see "Local model defaults" below). The tier is **skipped** when the server does not already hold that model (nothing is placed at runtime), and **deferred** — the node stays owed for the next run — while a code-graph embedding walk is running or free VRAM is below a floor derived from the model's own size (on-disk weights plus a KV-cache margin; 8192 MB when the size cannot be read; override `KG_SUMMARY_MIN_FREE_VRAM_MB`). A model already resident on the server needs no new VRAM, so the floor is not applied to it.
4. **OpenAI API (opt-in)** — needs a key **and** consent: the `kg_summary_openai_consent` app_state key (default false; set via launcher Preferences → KG Summaries; operator bypass `--force-api`). Costs apply. The only consent-gated tier: the cloud vendors are subscriptions and need no consent.
5. **`ANTHROPIC_API_KEY` direct** — legacy opt-in fallback, cost warning logged.
6. **Skip** — friendly log line naming why no tier was selectable; the per-node run exits 0.

Forced via env: `KG_SUMMARY_BACKEND=cli|kimi|zai|qwen|ollama|openai|api|skip` (`kimi` = Kimi Code, `zai` = z.ai GLM, `qwen` = QwenCloud, `api` = Anthropic direct, `openai` = OpenAI). Unset, the launcher's Preferences → KG Summaries backend pin applies (`kg_summary_backend_override`, empty = auto). A forced backend is not probed for availability — a forced `ollama` bypasses the walk/VRAM deferral — and a forced `openai` still needs consent (or `--force-api`).

## Length and coverage (v0.2.113)

- **Strictly shorter.** A stored text always has fewer characters than its source. The prompt states a limit scaled to the note (at most 1000 for the description, 500 for the summary, 300 for a chunk). An answer that is not shorter is asked for once more, then not stored: the entry's `omitted` map says `answer_not_shorter`.
- **The whole note is sent.** Only a text larger than the answering tier's window is cut (about 16 000 characters for the local model, 250 000 for OpenAI, 300 000 for the others): its beginning and end go out, with a line between them that says how much is left out.
- **Under 600 characters: no model call.** The entry records `omitted: source_too_short`, retrieval shows the note's own text, and nothing reports it as missing.
- **Older entries**: one whose text is as long as its note is rewritten once, by the next ordinary sync; every other entry stays. The rule's home is `vco_lib/summary_length.py`, shared with the code summaries and the summary node of a long document.

## What moves you DOWN the ladder (v0.2.92, extended v0.2.96)

The order above says which tier is preferred. Until v0.2.92 nothing said how to **leave** a tier that had stopped working: `cli_available()` cached only the result of the initial smoke test, so an account that hit its cap partway through a backfill kept spawning a real `claude -p` subprocess for every remaining node. Two gates now exist, and they are deliberately different kinds of thing.

**1. Circuit breaker — a TIER condition.** A request-time failure is classified (`classify_backend_failure`) and a tier that cannot serve is latched open for a cooldown; the ladder then descends and the node still gets its summary from the next tier.

| Reason | Trips after | Cooldown | Why |
|---|---|---|---|
| `rate_limit` | 1 occurrence | 900 s (`VCO_SUMMARY_BREAKER_COOLDOWN`) | Retrying cannot succeed, and the clock is not yours to move. |
| `auth` | 1 occurrence | 120 s (`VCO_SUMMARY_BREAKER_AUTH_COOLDOWN`) | Also unretryable — but *you* are the fix, and after re-authenticating you expect the next node to use the tier. |
| `quota` / `trust` | 1 occurrence | 18 000 s = 5 h (`VCO_SUMMARY_BREAKER_QUOTA_COOLDOWN`) | Budget exhaustion lasts the account window; an untrusted workspace ends only when a human re-accepts the dialog. A fresh trip of the **preferred** tier also records a `kg_summaries_degraded` deferral naming the pending rows (a fallback tier tripping while the preferred tier still serves only logs: nothing is degraded). |
| `capacity` (529/503/timeout) | 3 consecutive (`VCO_SUMMARY_BREAKER_CAPACITY_STRIKES`) | 60 s (`VCO_SUMMARY_BREAKER_CAPACITY_COOLDOWN`) | Transient and self-recovering; a permanent latch on one 529 would be its own bug. |
| `other` | 3 consecutive (`VCO_SUMMARY_BREAKER_OTHER_STRIKES`) | 18 000 s (`VCO_SUMMARY_BREAKER_OTHER_COOLDOWN`) | One unknown error never demotes, but an unclassified *storm* does (v0.2.96 — before it, a night of 304 consecutive failures never moved the breaker). |

The latch is a JSON file in the VCT state dir, not an in-process dict, because the generator runs **one process per node** — an in-process latch would be re-armed once per node. It expires rather than persisting: a recovered endpoint must work again without the user deleting a file. Kill switch `VCO_SUMMARY_BREAKER=off`. A backend named explicitly via `KG_SUMMARY_BACKEND` is never auto-demoted or substituted.

**2. Non-answer gate — a CONTENT condition.** A reply that is a refusal or a canned prompt-back (`"Ready. What do you need summarized?"`, `"I cannot..."`, an empty or sub-8-character string) is **not** a summary. `is_non_answer()` is prefix-anchored on purpose: a real technical summary may *mention* a refusal phrase, it does not *begin* with one. A non-answer **raises** and is never cached; it deliberately does **not** demote the tier and does **not** fall through to the next one — falling through is what would have hidden the Windows defect below, by quietly re-answering on the local model server. A content refusal (since v0.2.104) is **flagged, not final**: the node gets a `refused` entry in the `.node_formats.json` sidecar with no summary, one plain `REFUSED <path>` line is printed, the run exits 0 and never arms the auto-retry deferral — and the next ordinary sync tries the node again (a model may answer later, and a flagged entry is never treated as a usable summary). Other non-answers are not cached either: the per-node run exits 1, the `--all` run counts them and still exits 0. A cloud vendor's reply without a complete text ends the same way when no tier is left below it.

The read side matters as much as the write side: the generator (in both its per-node and `--all` modes) treats a *stored* non-answer as **not satisfied**, so poisoned rows regenerate on the next ordinary run with no user action. A stored non-answer chunk summary invalidates its entry; a **missing** chunk summary does not — absent is not poisoned, and treating it as such would re-run two whole-node LLM calls on every sync for any node whose chunk fetch keeps failing.

Observability: every demotion, skipped tier and fallback prints a line naming the tier and the reason, and the sidecar's `backend` field records the tier that ACTUALLY answered — a summary produced by the local model server is never reported as one produced by the CLI.

## Local model defaults (per model family — the Ollama-era sampling table, kept for llama.cpp; [[uses::Ollama]] is the lineage)

| Family | temperature | top_p | top_k | num_predict | Notes |
|---|---|---|---|---|---|
| qwen3.5 / qwen3 | 0.5 | 0.8 | 20 | 1024 | `repeat_penalty` 1.1; pass `think: false`; `<think>` blocks stripped post-hoc (Ollama 0.5+ recognizes) |
| gemma4 / gemma3 | 0.8 | 0.95 | 64 | 1024 | No thinking-mode quirks; accepts system prompts |

Any other family gets temperature 0.4, top_p 0.9, num_predict 1024. Override the sampling params via `KG_SUMMARY_OLLAMA_OPTIONS='{...}'`. The context window is not a request option: the served window is the local model server's preset (the registry row's `context`, 8192), the same for every caller, so each model stays ONE resident copy; a `num_ctx` inside `KG_SUMMARY_OLLAMA_OPTIONS` is dropped with a stderr note. The former `VCO_OLLAMA_GENERATE_NUM_CTX` override is retired (v0.2.111) and changes nothing.

The model is resolved by `vco_lib.summary_model` (`python -m vco_lib.summary_model` prints it and the rule that chose it): `KG_SUMMARY_OLLAMA_MODEL`, else the Preferences "Local model" pick, else the model install recorded and pulled, else the hardware tier — on a GPU, the strongest of `qwen3.5:9b` (≈9.1 GB+ VRAM) and `qwen3.5:4b` (≈4.9 GB+) whose free-VRAM floor the card can hold (the tier table calls the same floor function the runtime guard applies, so it never assigns a model the guard would refuse); `gemma4:e4b` on a capable CPU with no GPU; `qwen3.5:0.8b` otherwise.

## Title resolution

The generator extracts the node title from the YAML frontmatter `title:` field. When the frontmatter omits a title (or the file has no frontmatter block at all), it falls back to the body H1 (`# Heading`), then to the file name, as the search index does. Only a file with no text is skipped, with a log line. Well-formed nodes carry the standard frontmatter (`title`, `type`, `tags`, `created`, `updated`, `status`) which the rest of the graph-integrity tooling relies on.

## Files

- `templates/scripts/summary_backends.py` — the shared ladder: backend selection, circuit breaker, `is_non_answer`. ONE implementation; every other file here calls it rather than copying it.
- `templates/scripts/generate-kg-summary.py` — the ONE writer of the same sidecar: the per-node runtime generator (canonical; rendered into `<project>/.claude/scripts/` at install time) and, since v0.2.103, the manual `--all` bulk backfill (merged in from the retired `claude_mcp_servers/scripts/generate_node_formats.py`) also spawned by `sync_knowledge_graph._regen_node_formats_after_full_sync()`. One writer means the non-answer validity gate has exactly one home — no second writer can re-poison a row the first healed.
- `templates/hooks/kg-summary-generator.sh` — PostToolUse hook source (rendered into `<project>/.claude/hooks/` at install time, background, debounced)
- `launcher/src-tauri/src/commands/kg_summary.rs` — the launcher's walk over the same generator; parses the backend line and the no-backend/cooling-down lines out of its stdout
- `knowledge/.node_formats.json` — output destination (per-project)

## Bulk `--all` exit codes

The bulk pass saves the sidecar atomically after each generated node (a kill mid-run keeps every finished node) and has no whole-run wall-clock cap — the per-call timeout already bounds a hung backend. Its exit code tells the bulk callers (the post-sync refresh in `sync_knowledge_graph.py`, the schema-migration regeneration) what is owed:

| Exit | Meaning | What kg-sync records |
|---|---|---|
| `0` | the pass completed — nodes may be skipped (unchanged, archived, too short), refused (flagged in the sidecar) or unanswered; the next sync retries the last two | nothing |
| `1` | a node errored for a non-refusal reason (transport, parse) — possibly transient | `kg_node_formats_refresh_failed` (auto-retryable) |
| `3` | no summary backend was selectable (deferred or unconfigured) — nothing written, nodes stay owed | `kg_node_formats_backend_unavailable` (environmental), never an auto-retry of a full sync |

`2` is argparse's usage error and is deliberately not reused.

## Failure modes (recurring)

- **30s timeout too short** for large nodes (~9k chars body) → per-call timeout bumped to 180s, 600s for the cloud vendors (`KG_SUMMARY_TIMEOUT`). The hook runs the generator `nohup` in the background, so the per-call timeout doesn't gate the user.
- **Race condition** when 4-way parallel generators wrote to the same JSON file → last-writer-wins, only a fraction of saves persisted. Fix: backfill runs sequentially — today the one `--all` pass in a single process, saving atomically after each node; the runtime hook is single-call so unaffected.
- **Skipped nodes missing title** → the generator falls back to the body H1, then to the file name, so only a file with no text is skipped.
- **Cached non-answers, frozen by the hash gate** (v0.2.92) → a field scan found 43% of one project's stored summaries holding `"Ready. What do you need summarized?"`. The content hash of the unchanged source file kept matching, so the row never regenerated. Root cause was the Windows argv defect below, not model quality; the fix has two halves — stop producing them (stdin), and stop treating a stored one as satisfied (the non-answer gate above).

## Cross-platform footguns

These all pass local Linux/macOS tests but bite Windows + CI:

- **Windows `.cmd` shim re-parses argv — a newline in the prompt TERMINATED the command** (v0.2.92, and the root cause of the 43% above):
  `claude` ships from npm as a `.cmd` shim, so `CreateProcess` routes it through `cmd.exe`, which **re-parses the arguments**. The prompt was passed as an argv element and contained `SYSTEM_PROMPT + "\n\n" + body` — the embedded newline ended the command line, the model received the system prompt alone, and replied `"Ready. What do you need summarized?"`. Windows-only incidence, which is why a Linux box showed 0/821 poisoned KG entries while the field report showed 43%. Node bodies also contain `&`, `|` and `%`, i.e. the BatBadBut injection shape. **Fix: the prompt goes over stdin, never argv.** Lesson: on Windows an argv element is not a value, it is text a second parser will read.

- **Windows PATHEXT — bare-name subprocess** ([[implements::silent-fallback-anti-pattern]]):
  `subprocess.run(["claude", ...])` on Windows fails with `FileNotFoundError` when `claude` ships as `.cmd`/`.bat` via npm — Python's subprocess.run does NOT honor PATHEXT for bare names. Meanwhile `shutil.which("claude")` DOES find `.cmd`/`.bat`. Result: `cli_available()` says yes, then 3 consecutive call failures trip the fail-fast threshold → red banner with cryptic traceback. Lesson: always resolve via `shutil.which` and pass the absolute path to subprocess.run, never the bare name. Applies to ALL python subprocess invocations of npm-shipped CLIs on Windows.

- **Properly separated env vars** (project-root vs orchestrator-root):
  - `KG_PROJECT_ROOT` = the project being summarized (used for `FORMATS_PATH`, `KNOWLEDGE_DIR`, `LOG_PATH`)
  - `VCT_ORCHESTRATOR_ROOT` = where `claude_mcp_servers/` lives (used for `sys.path.insert` to import Weaviate)
  These are different concerns. Conflating them via a single env var silently breaks per-project installs whenever the project lacks its own `claude_mcp_servers/`. Resolution chain: env var → `KG_PROJECT_ROOT`-has-`claude_mcp_servers` → script's `parent.parent.parent` fallback.

- **WEAVIATE_URL / GRPC_PORT plumbing dead-weight**:
  If the caller sets `WEAVIATE_URL` env but the script hardcodes `host="localhost", port=8081`, non-default Weaviate ports silently degrade multi-chunk lookup to single-summary mode. Fix: parse via `urllib.parse.urlparse(os.getenv("WEAVIATE_URL", ...))` + honor `GRPC_PORT`.

[[uses::Ollama]]
[[uses::Claude Code Hooks]]
[[implements::Auto-Update Pattern]]
[[relatedTo::Hook Path Resolution Priority — Portable Multi-Host Support]]
