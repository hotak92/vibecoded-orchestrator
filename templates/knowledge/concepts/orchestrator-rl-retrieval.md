---
title: Orchestrator RL Retrieval
type: concept
tags: [mid-level-architecture, vibecoded-orchestrator, reinforcement-learning, retrieval, weaviate, context-injection]
created: 2026-04-27T18:30:00Z
updated: 2026-12-11T12:00:00Z
status: active
---

# Orchestrator RL Retrieval

> **Ships with VCO — free, no licence.** Since v0.2.106 the RL reranker is part of the public repository (AGPL-3.0): source in `claude_mcp_servers/rl_reranker/`, image built locally from the checkout, weights bundled through `weights/manifest.json`. There is no paid tier for it any more and no licence gate; the earlier Pro-tier / GHCR-distribution design this node used to describe is retired.

The RL retrieval system wraps Weaviate searches with a reinforcement-learning reranking layer. When Claude searches the knowledge graph, the system over-fetches candidates from Weaviate, sends them (with their vectors) to an RL server for reranking based on learned relevance signals, and returns the reordered results. Retrieval and citation events are always logged (owner rule: training data is collected whatever the scoring state); training steps update the reranker.

## Deployment (v0.2.106 shape)

The reranker ships in the orchestrator repository itself:

- **Source**: `claude_mcp_servers/rl_reranker/` in the public AGPL repo — server (`rl_server.py`), model (`rl_model.py`), bundled-weights reader (`bundled_weights.py`), offline training pipeline (`training/`).
- **Image**: built LOCALLY at install/update from `claude_mcp_servers/rl_reranker/Dockerfile` (`install.method = "container_build"` in `vct-module.json`) as `localhost/vco-rl-reranker:<version>-<variant>`. No registry pull, no pull token, no licence check. A start of the module rebuilds the image if it is missing or built for the wrong GPU variant.
- **Scope**: one global container per machine (default host port 11450), serving every project; requests carry the `X-VCT-Project-ID` header, and each project has its own model (saved under `state/projects/<project_id>/`). Cross-project leakage is impossible by construction — each project's model only trains on its own citation pattern, and there is no shared global model.

**Wiring**: the launcher deliberately does NOT propagate `RL_SERVER_URL` / `RL_SERVER_PORT` into `.claude/settings.json env` for MCP subprocesses. The MCP's client resolves the container's address as: env override first, then the hub-resolved `rl_server_port` from the project config (V52-AA — the port recorded in `module_ports`). `rl_doctor` resolves through the same shared function, so the doctor can never say "not wired" where the MCP finds the container.

**Scoring gates** (in order, one home each):
1. The shipped **scoring lock** `vco_lib/rl_scoring_lock.toml` — lifted in v0.2.106 (`locked = false`, owner ruling 2026-11-12); when set, reranking is off in every state (an explicit per-project row, a host-wide row, nothing overrides it). It gates scoring only, never event logging.
2. The per-project toggle `rl_reranker_enabled_for_project` (hub-served; launcher Modules panel). An explicit choice (the project's, else the host-wide one) wins both ways; with none, the default follows the bundled weights (owner ruling 2026-11-12): on only when `weights/manifest.json` names a trained `current` model for the active embedding profile — none ships yet, so off today. One decision, `vco_lib/rl_scoring_default.py`, which the hub and launcher call; an unreadable manifest, an unknown profile, or a toggle that cannot be read are all off.
3. The container's **per-project serving gate** (below): with the toggle on, a project's own model reranks its searches only once it qualifies; until then the project keeps its own search order, exactly as with the toggle off.

The pre-v0.2.106 licence gate (`feature_enabled("rl_retrieval")`) is gone — every install may use the reranker.

**Weights**: bundled in the repo through `claude_mcp_servers/rl_reranker/weights/manifest.json` (per-profile `current`, sha256-pinned; qwen3 and arctic ship together, owner rule). No trained weights ship (owner ruling 2026-11-12: no global weights); the container announces its per-project gate (`per_project_gate` on `/health`), so the client calls it without a trained base, and a project that has not qualified gets its search order back (`serving: "search_order"`) — a cold start never reranks with a shipped or base model. Weights ownership on disk follows `vco_lib/rl_weights_ownership.toml` (symlink / marked copy = managed by the launcher; other files = the user's).

**Training** (v0.2.106; method fixed 2026-12-11): an offline pipeline exports launcher.db events to text-free float16 shards (`training/export.py`; one export = one user, the newest 250 000 events per project and type by default, read page by page), trains per-profile or per-project (`training/shard_trainer.py`) and evaluates against plain cosine (`training/eval_harness.py`). The label is usage, within a query: a SHOWN node is 1 if literally cited, 0 if not; a literally cited candidate that was NOT shown is a separate, weaker label kind (0.5 by default); a candidate neither shown nor cited is never a sample, never a negative; the answer-cosine target only breaks ties. The `v2r` network scores cosine plus a residual whose last layer starts at zero, so training starts at exact cosine. A run keeps the epoch that meets the two-legged bar (NDCG@10 +2% AND cited-node MRR@10 not below cosine by more than 0.01 — non-inferiority, owner ruling 2026-12-13, the same rule offline and live) on validation, with a 24 h purge gap before the time hold-out, and reports memorisation slices (new cited nodes, new sessions). `ship` refuses unless both profiles meet both legs on every split, the data spans at least 3 distinct users, and a leave-one-user-out run passes (`transfer.py louo`). No weights ship. Global model, three user choices (owner ruling 2026-12-13): keep the one VCO distributes, train this machine's copy from all your own projects (`/global/retrain`, never leaves the machine), or tune per project (online learning, the default); every project still reranks only while its own gate passes. The product is **per-project online learning** (`online_learning.py`): each scored citation is posted to `/rl_update` (pre-packed payloads carrying which nodes were shown) by whichever scorer computed it — the turn-end drain (`rl_drain_citations.py`, nearly all of them) or the MCP answer monitor — through one helper, `rl_client/learner_feed.py`: once per task (an `.rl_sent` marker in `.claude/state/rl_drain/`), only when a node was shown, only to the project's own model, never a code search or a soft label, and with no container call while reranking or online training is off; the container never writes events, and every 32 events a bounded round trains that project's own model with the one objective (`objective.batch_loss` — `/finetune` and Reset + specialize fit the same objective). Each round first SCORES the events that arrived since the last one with the model in place (model, plain cosine, search order: NDCG@10 and cited-node MRR@10 per query) and only then trains on them, so the project accumulates a **prequential record**: every query scored by a model that had not trained on it (persisted beside the model, no vectors; cleared when the model is replaced).

**Serving gate** (owner rulings 2026-11-12 and 2026-12-11): the bar is judged on the WHOLE prequential record. No verdict before 300 queries and 50 that cite a node; then every round is a check (a floor, not the expected wait: a model that keeps the cited node where cosine does needs several hundred citing queries to be served, about 460 when it ties cosine on every one, a median of about 600 to 3,800 when the difference varies). Each half of the bar has its own anytime-valid betting e-process (`ranking_metrics.gate_evidence`; NDCG half: model NDCG minus 1.02 × cosine's; MRR half: model minus cosine cited-node MRR plus a 0.01 non-inferiority margin; on queries the model served, each node it showed is weighted by an inverse-propensity correction, `p_plain(n, r)` (how often the plain order shows a candidate at cosine rank r on a query showing n; floored at 0.05; the served model showed it with probability 1), so the model's own exposure cannot confirm it, however rarely it promotes; the `exposure` module is the one home of the rule, offline and live); the model is served while BOTH reach 1/0.10, and by Ville's inequality the chance of EVER serving a model that never meets a half is at most 10% however many checks are made. The MRR half counts only citations of nodes plain cosine ranks in its own top 10 of the candidates (`GATE_EXPOSURE_TOP_K`, an explicit cut, not the 3-item hook injection): a citation of a node only the model surfaced is the model confirming its own order. It replaced (2026-12-11) per-check confidence `1 - 0.10/(k(k+1))` with paired normal bounds, whose guarantee was only approximate — a rare heavy loss could pass it. Earlier still, a held-out window re-tested every round passed lucky windows (winner's curse). Known limits: a model that only becomes good late is judged on its whole history (slow to qualify), and a long good history keeps the evidence high for a while after the model degrades. `/project_status` (`record`, `checks`, `last_check`, `served_searches`), the module-DB row `rl_online_state` (the launcher's RL panel) and `rl_doctor` show the record, the last check's evidence and lower bounds, and what the served searches got.

[[implements::Reinforcement Learning]] [[uses::Weaviate]] [[relatedTo::Orchestrator Knowledge Graph]] [[relatedTo::Orchestrator MCP Servers]] [[relatedTo::Orchestrator Context Management]]

## Why a Reranker

Standard Weaviate hybrid search returns results ranked by BM25 + vector similarity. This is a reasonable baseline but does not account for:

- Which detail level (titles / descriptions / full) produces the best downstream answer.
- Which result positions Claude actually uses.
- Domain-specific relevance patterns in this project.
- Whether the same node was already injected into context earlier in the session.

The RL layer learns these patterns by observing search sessions and using call-sequence as a proxy for implicit feedback.

## Architecture (protocol v2 — client-sent vectors)

```
Claude calls hybrid_search(query, limit=5)
        |
[weaviate_mcp/server.py]
        |
        +-- Over-fetch from Weaviate: limit * 2 = 10 candidates
        |     (each candidate carries the vectors the retrieval event logs)
        |
        +-- POST http://127.0.0.1:<rl_port>/cache_nodes
        |     Body (rl_client/rerank_wire.py, float16/base64, de-duplicated):
        |       query vector + per-node vector, linked vectors and
        |       type names — the SAME feature selection the training export uses
        |
        |     RL Server (rl_server.py):
        |       1. Load the model for the active profile (bundled weights,
        |          or a local checkpoint that earned its place)
        |       2. Score each candidate (RLModel._build_inputs)
        |       3. Return the reranked order + scores (top-limit items)
        |       4. Training happens through /rl_update (pre-packed payloads)
        |
        +-- Return top-limit items to Claude (the caller's own dicts,
            in the served order)
```

The server EMBEDS NOTHING — the client sends every vector it already computed for logging (since v0.2.106 the server has no Ollama dependency at all; the `--ollama-url` option is gone). A negotiation probe (`/health`) is taken once per client instance; the container is called only when the verdict is `compatible` (trained weights, matching embedding space, current protocol).

## RL Server

A lightweight aiohttp process (`python -m rl_reranker.rl_server`; the container runs the same module) that:

1. Maintains one model per project and profile in memory (`state/projects/<project_id>/`, a seeded fresh network on a project's first event), each with its online learner and serving gate; a project that has not qualified is answered with its own search order.
2. Exposes `/cache_nodes` (score + reorder) and `/health` (protocol version, embedding space, trained flag) for the `weaviate-kg` MCP client, plus lifecycle endpoints (`/rotate_weights`, `/reset`, `/finetune`; `/global/retrain` trains this machine's global model from the user's own projects) the launcher drives without restarting the container.
3. Trains through `/rl_update`; the turn-end drain and the MCP send pre-packed payloads; the container writes no events.

**Model architecture** (v0.2.0, `rl_model.py`): 7 entity slots (query, target, 5 linked) through a shared encoder (Linear+SiLU, emb_dim → 512 → 448 → 128) with type embeddings and per-slot cosine scalars, twin tracks with a cross-path query×target mixer, a 2-layer transformer tail (pre-norm MHA + FFN) and a 5-layer MLP head (~1.78M params at emb_dim 1024): `v2` ends in a sigmoid score; `v2r`, the default for new networks since 2026-12-11, outputs cos(query, node) plus that head's unbounded residual, whose last layer starts at zero. Per-text-embedding-source profiles (qwen3 / arctic / openai) each have their own weights. The v0.1.x network is preserved in `rl_model_v1.py` for A/B comparison and rollback.

**Training signal** (2026-12-11): the literal citations of an answer, read against the nodes the agent was SHOWN (`shown_rank` in the retrieval event) — see Training above. A node the agent never saw and did not cite carries no signal either way.

**Graceful degradation**: if the RL server is unavailable, the MCP server falls back to standard Weaviate ranking without error. A genuine fault (container down, too old, wrong embedding space, timeout) keeps the search order and is counted as a fallback; "no container wired" and "not trained" are legitimate off states and are not counted.

## Over-Fetch Pattern

The pipeline fetches `2 × limit` candidates from Weaviate (`KG_OVERFETCH_MULTIPLIER`, default 2, resolved in `rl_state.py`) so the RL reranker has a pool to reorder. With the default `limit=5` it fetches 10 candidates and returns the best 5. This is the standard "retrieve-then-rerank" pattern. The 2x over-fetch ratio is conservative; higher ratios improve recall at the cost of RL inference latency.

## Call-Sequence Tracking

Each MCP session maintains an `_rl_call_seq` integer that increments on every search. Passed with each request so the training side can:

- Detect when the same node appears in multiple searches within a session (implicit positive signal).
- Track the answer horizon — how long after retrieval does Claude use the information.

## Session-Level Deduplication

The pre-edit-context-inject hook tracks which KG and code-graph nodes have already been injected into context during the current session. When a node appears in a new search result:

1. Checks `${TMPDIR:-/tmp}/claude_seen_nodes_${SESSION_ID}` for the node ID.
2. Skips re-injection if the node was recently injected (within same session).
3. Resets dedup tracking on compaction (fresh context state).

Prevents repetitive context bloat when the same pattern nodes match multiple similar queries.

## Node Summaries

KG node metadata (descriptions, summaries, chunk summaries) is generated on-write and stored in `knowledge/.node_formats.json` (see [[KG-Summary Generation Pipeline — Backend Ladder]]):

```json
{
  "knowledge/concepts/foo.md": {
    "title": "Foo Pattern",
    "description": "3-4 sentence overview",
    "summary": "1-2 sentence whole-node summary",
    "chunk_summaries": {"1": "...", "2": "..."},
    "total_chunks": 2,
    "generated_at": "2026-04-11T...",
    "content_hash": "abc123..."
  }
}
```

**Consumption**:
- The `summary` tier of `hybrid_search` returns these descriptions instead of full content; the `full` tier returns the full markdown body.
- Training-side features come from the logged events (vectors + citations); summaries are a retrieval-time tier, not a server input.

## Retrieval Logging

Retrieval events go through the hub-backed `rl_events` writer (the `rl_client` telemetry); `.claude/logs/YYYY-MM-DD_retrieval_expansion.jsonl` records the detail-level choices:

```json
{
  "timestamp": "2026-04-09T10:00:00Z",
  "query": "authentication patterns",
  "detail_level": "descriptions",
  "fetched": 20,
  "returned": 10,
  "detail_bonus": 0.3,
  "rl_reranked": true
}
```

**Detail-level bonuses** (reward shaping):
- `titles`: +0.0 — used for browsing, low value
- `descriptions`: +0.3 — default, medium value
- `full`: +0.8 — used when implementing, high value

These bonuses bias the RL model to learn that full-detail retrievals are more valuable than title-only browsing. Logging happens whatever the scoring lock says — training data is always collected.

## Answer-Window Extraction

The RL monitor extracts agent output from the transcript to compute cosine similarity between retrieved nodes and what the agent actually produced. The `_rl_extract_answer_window()` function in `weaviate_mcp/server.py` scans forward from the KG search tool_use block and collects:

- `text` blocks — the visible chat response
- `thinking` blocks — internal reasoning
- `Write` tool_use blocks — the `content` parameter (truncated to 20K chars per call)
- `Edit` tool_use blocks — the `new_string` parameter (truncated to 20K chars; excludes `old_string`)

Write/Edit inclusion is critical because agents frequently write findings to files rather than explaining them in chat. Without this, nodes whose content was written to a file would receive zero reward signal, biasing training toward "explain in chat" behavior. The 20K per-tool-call truncation prevents a single large file write from consuming the entire 64K answer budget.

## Comparison to Standard RAG

| Feature | Standard RAG | RL Retrieval |
|---|---|---|
| Ranking | BM25 + vector | Learned reranking |
| Adaptation | None | Per-project online + offline training |
| Detail level | Fixed | Reward-shaped |
| Personalization | None | Session-aware |
| Dedup | None | Session-level |
| Fallback | N/A | Graceful to BM25 |

## Integration Points

- **weaviate-kg MCP server**: negotiation-gated `/cache_nodes` call on every `hybrid_search` invocation.
- **pre-edit-context-inject.sh**: uses RL scoring + dedup when building edit-time context.
- **kg-summary-generator.sh**: background job generates summaries on KG edits.
- **Logs**: hub `rl_events` (retrieval + citation events) + `.claude/logs/YYYY-MM-DD_retrieval_expansion.jsonl` (detail choices).
