# RL reranker (`vct-rl-reranker`)

Reinforcement-learning reranker for the orchestrator's knowledge graph. Part of
the orchestrator (AGPL-3.0) since v0.2.106; no licence is needed.

## What this is

A small HTTP server (`rl_server.py`) that the Weaviate MCP server calls
after every hybrid search to rerank candidate results before returning
them to the agent. Reranking is learned online, per project
(`online_learning.py`, v0.2.106): the MCP posts each answer's citation event
(which retrieved nodes the answer used, with their frozen vectors), and the
server trains that project's own `RLModel` (small PyTorch network) on them in
bounded rounds with the offline trainer's objective (`objective.py`). A
project's model reranks its searches only while it beats plain cosine
ordering on the project's own cumulative PREQUENTIAL record — every query
scored, at the first round after it arrived, by the model in place at that
round, before that model trained on it. The bar has two halves: the NDCG@10 gain
over cosine at least +2% AND the cited node's MRR@10 not inferior to cosine's
(below it by at most `ranking_metrics.MRR_NONINFERIORITY_MARGIN` = 0.01, shown
with confidence — owner ruling 2026-12-13; the same rule offline). Each
half is judged by an anytime-valid betting e-process over the whole record
(`ranking_metrics.gate_evidence`); the model is served while BOTH reach
1 / 0.10, so the chance of ever serving a model that never meets a half is at
most 10% however many checks are made (Ville's inequality). The MRR half
counts only citations of nodes plain cosine ranks in its own top 10 of the
candidates (`ranking_metrics.GATE_EXPOSURE_TOP_K`, an explicit cut — not the
3-item hook injection), and on every query scored while the model was served
each candidate the model SHOWED is weighted by how likely the plain order was to
show it (the `exposure` module, the one home of the rule, used offline too: the
served model showed it with probability 1, so its inverse-propensity weight is
`p_plain(n, r)`, the plain order's show rate at plain cosine rank r on a query
showing n candidates, floored at 0.05; every other candidate and every
plain-order query weighs 1; the derivation is in the `exposure` docstring, why
the e-process stays valid with weighted observations in `ranking_metrics`), so a
served model cannot confirm its own order, however rarely and from however many
ranks it promotes. A new
project's model starts as exact cosine (the `v2r` network: cosine plus a
learned residual whose last layer starts at zero). The first check comes once
the record holds 300 queries and 50 that cite such a node; that is a floor, not
the expected wait: a model that keeps the cited node where cosine does needs
several hundred citing queries before the evidence can serve it (about 460 when
it ties cosine on every one, a median of about 600 to 3,800 when the difference
varies from query to query). Until it passes, and from
the first check it fails, the server hands the client its own search order
back. The
MCP-side client is `claude_mcp_servers/rl_client`.

Whether the container is called at all is decided on the client side: RL
scoring is opt-in per project (off by default; the scoring lock
`vco_lib/rl_scoring_lock.toml` is lifted since v0.2.106, owner ruling
2026-11-12). With the toggle off nothing is sent to the container. Retrieval
and citation events are logged either way, so there is data to train on.

## HTTP API

The container exposes a small aiohttp server on port `11450` by default.
There are 8 endpoints — 3 inherited from v0.1.0 plus 5 added in v0.1.1 for
launcher-driven model-lifecycle management.

### v0.1.0 — retrieval + online training

| Method | Path           | Purpose |
|--------|----------------|---------|
| GET    | `/health`      | Liveness + weights state: `{ "ok": true, "model": "RLModel loaded" \| "not trained", "trained": bool, "weights": { "profile", "loaded_version", "bundled_version" }, "per_project_gate": true, "online_learning": { "projects_loaded", "projects_serving_model", "bar" }, ... }`. |
| POST   | `/cache_nodes` | Score one search's candidates with the routed project's model and return the reranked order + scores (`scored: true`, `serving: "model"`) — or, while that project's model does not pass its own check (or the request has no project id), the identity order with `scored: false`, `serving: "search_order"` and the `reason`. The client sends the vectors it already logs (query vector, node vectors, linked vectors, node types) as float16 in a `features` block (`claude_mcp_servers/rl_client/rerank_wire.py`, wire protocol 2); the container embeds nothing. A body without `features` gets 422. |
| POST   | `/rl_update`   | Submit citation events (`tasks: {task_id: {nodes_packed, query_emb, cosine_sims, literal_cited, cross_encoder_cited}}`, `RLClient.rl_update_v3`) to the routed project's online learner; every 32 events a round runs off the event loop: it scores the events that arrived since the last round with the model in place, then trains on them, then checks the gate on the cumulative record. Sent by the turn-end drain and the MCP answer monitor through one helper (`rl_client/learner_feed.py`), once per citation, only for searches whose nodes were shown (`shown_rank`); code searches and soft labels are not sent. No project id = nothing learned (`skipped: "no_project_id"`). |
| GET    | `/project_status` | The routed project's online learning and serving gate: serving yes/no and why; the prequential record (`record`: queries, citing queries, NDCG@10 / cited-node MRR@10 of the model, of cosine and of the search order); the check count `checks` and the last check (`last_check`: k, its confidence, the lower bounds that decided — `ndcg_gain_lb`, `mrr_diff_lb`); what the searches the model actually served got (`served_searches`); the bar (`bar`: +2%, error budget 0.10, first check at 300 queries / 50 citing; `plain_show_rates`: the plain order's show rates the exposure weights read); events seen / trained, how often serving was stopped. |

### v0.1.1 — model lifecycle (launcher-driven)

| Method | Path                | Purpose |
|--------|---------------------|---------|
| POST   | `/rotate_weights`   | Hot-swap the loaded RLModel to a different `.pt` checkpoint without restarting the container. |
| POST   | `/reset`            | Fork (or fork + offline-specialize) this project's local model from the global checkpoint, or (`"strategy": "bundled"`) re-seed it from the shipped checkpoint — 404 "not trained" when none ships. |
| POST   | `/finetune`         | Spawn an async offline-training pass on the project's events log. Returns `job_id`. |
| GET    | `/finetune_status`  | Poll the state of a `job_id` returned by `/finetune` or `/reset` or `/global/retrain`. |
| POST   | `/global/retrain`   | Train this machine's global model from the user's own projects (`base: "bundled"` starts it from the shipped checkpoint; 404 "not trained" before any change when none ships). The training read is streamed within `RL_TRAINING_MAX_EVENTS` (250 000 per event type) and a retained-memory budget `RL_TRAINING_MEMORY_BUDGET_MB` (2048; citations are kept as compact target maps, never their answer embeddings — `hub_event_loader.DEFAULT_MEMORY_BUDGET_MB` has the numbers). The budget is shared fairly: each project may fill an equal share of what is left among the projects still to read (`hub_event_loader.fair_share_limit`), its citation pass at most a quarter of its share, and the job result names any project that gave no training query. |

#### Wire shapes (v0.1.1)

`POST /rotate_weights`

```json
// Request
{ "weights_path": "/data/state/rl_model_arctic_2026-05-23.pt" }

// 200 OK
{ "ok": true, "loaded": "/data/state/rl_model_arctic_2026-05-23.pt", "emb_dim": 1024 }

// 400 — missing / outside /data/state/ or /data/global/
{ "ok": false, "error": "weights_path must be an absolute path under /data/state/ or /data/global/" }

// 500 — torch couldn't load the checkpoint
{ "ok": false, "error": "load failed: <torch exception>" }
```

`POST /reset`

```json
// Request — strategy="fork": just copy global → project, reload.
{ "strategy": "fork", "days": 30 }

// Request — strategy="fork_and_specialize": fork + kick off background offline training.
{ "strategy": "fork_and_specialize", "days": 30 }

// 200 OK (fork)
{ "ok": true, "strategy": "fork", "weights_path": "/data/state/rl_model_arctic_1024.pt", "job_id": null }

// 200 OK (fork_and_specialize)
{ "ok": true, "strategy": "fork_and_specialize", "weights_path": "/data/state/rl_model_arctic_1024.pt", "job_id": "8f1c…" }

// 404 — no global weights file for this (tag, dim)
{ "ok": false, "error": "global weights not found at /data/global/rl_model_arctic_1024.pt. Set RL_GLOBAL_WEIGHTS_DIR or place the file before /reset." }
```

`POST /finetune`

```jsonc
// Request — DB-only (v0.2.11+). The project is taken from the
// `X-VCT-Project-ID` HEADER (not the body); events are read from launcher.db
// via the hub. A request with no header / the `_base` sentinel → 400.
// Header:  X-VCT-Project-ID: <project-id>
{
  "base_weights_path": "/data/state/rl_model_arctic_1024.pt",
  "days":              30
  // "events_path" is accepted but IGNORED (back-compat with pre-cutover launchers)
}

// 202 Accepted — job is running in the background
{ "job_id": "8f1c4b6d…" }
```

`GET /finetune_status?job_id=<uuid>`

```json
// 200 OK — in progress
{ "state": "running", "percent": 42, "message": "Running training…" }

// 200 OK — terminal success. ``state == "done"`` matches the launcher's
// `run_finetune_then_rotate` poll-loop in rl_service.rs.
{
  "state":               "done",
  "percent":             100,
  "message":             "Fine-tune complete",
  "result_weights_path": "/data/state/rl_model_arctic_1024_finetuned.pt"
}

// 200 OK — failure. The launcher treats "failed" or "error" as terminal failure.
{ "state": "failed", "reason": "training error: <details>" }

// 404 — unknown job_id (e.g. container restarted)
{ "error": "unknown job_id" }
```

`POST /global/retrain` — trains THIS machine's global model from the user's
own projects (see "Global model: the three choices" below).

```jsonc
// Request (DB-only). base: "current" (default) trains the global model in
// place; "bundled" first replaces it with the checkpoint the image ships.
{ "mode": "offline", "project_ids": ["proj-a", "proj-b"], "days": 30, "base": "bundled" }

// 202 Accepted — poll /finetune_status
{ "job_id": "..." }

// 404 — base "bundled" with no trained checkpoint shipped: refused BEFORE
// anything changes
{ "ok": false, "error": "not trained: no bundled weights ship for profile 'qwen3'" }
```

### Global model: the three choices

Owner ruling 2026-12-13: VCO distributes ONE global model per embedding
profile (the bundled checkpoint); each user may

1. **keep it as it is** — "Use the shipped weights" (`/reset`
   `strategy=bundled`) with "Disable online training for this project", or
   "Use global model (read-only)" (`rl_use_global`) while no global model of
   their own exists: the server then seeds the global slot from the shipped
   checkpoint (`_ensure_global_model_loaded`), and `/reset strategy=fork`
   forks from it too;
2. **train it from all their own projects** — mark projects as global
   training sources and run "Offline training pass on current model" or
   "Shipped weights + offline pass on top" (`/global/retrain`); projects use
   it with `rl_use_global`;
3. **tune per project** — the default: per-project online learning, plus
   `/finetune` and "Reset + offline-specialize".

Whatever a project uses, it reranks only while that project's own gate
passes on it (a model swap starts a new record). A global model trained on a
machine never leaves it. The global weights VCO ships are a different thing:
they need data from at least 3 users and a leave-one-user-out pass ("Training
the shipped weights"). Before the 2026-12-13 ruling `/global/retrain` was
refused with 409 on that rule, and the GUI chain "Shipped weights + offline
pass on top" reset the project's model before failing (round-3 review B4-M3).

#### Security notes

All paths in v0.1.1 request bodies are validated against an allowlist of
container-side bind-mount roots (`/data/state/`, `/data/global/`, `/data/logs/`)
*after* `Path.resolve()` so `..` traversal is rejected. Anything outside
those roots returns `400` with a clear error message. This matters because
the endpoints are reachable from the host loopback by anything that knows
the container's port — including code that isn't the orchestrator launcher.

#### Job lifecycle

`/finetune`, `/reset?strategy=fork_and_specialize`, and `/global/retrain`
spawn an in-process `asyncio` task and register it under a UUID in the
server's `_jobs` registry. Jobs are NOT persisted: a container restart
drops every in-flight job's state. Callers (the launcher) treat a 404
from `/finetune_status` as "job vanished — fall through to the next
step". The launcher already implements this fallback path in
`run_finetune_then_rotate`.

The result weights from `/finetune` are written to
`<state>/rl_model_<tag>_finetuned.pt` — a sibling of the active weights
file. The caller decides when to swap them in via a deliberate
`/rotate_weights` call; the server doesn't auto-rotate.

## Per-embedding-source networks

Each KG text-embedding source gets its own RLModel weights file:

| ACTIVE_EMBEDDING | RL tag             | dim  |
|------------------|--------------------|------|
| qwen3            | qwen3_1024         | 1024 |
| arctic           | arctic_1024        | 1024 |
| openai           | openai_3small_1536 | 1536 |

Different embedding models live in different latent spaces; reusing one
network across sources causes catastrophic interference. The mapping is
applied at process startup (`rl_server.py::_resolve_model_tag_and_dim`)
and the resolved tag drives both the loaded `.pt` file and the v2 log
schema's `embedding_source` field.

**Scope**: KG retrieval only (text embeddings). Code-graph reranking
will ship in a separate future module (`vct-code-reranker`) with its
own global model and per-project forks. The `codesage` 2048-dim entry
was removed from this table on 2026-05-19. Open to adding future text
embedders (e.g. `jina`); the table is data-driven.

## v2 log schema

Every retrieval event in `rl_events.jsonl` carries `schema_version: 2`
plus `embedding_source`, `embedding_dim`, `embedding_model`. The offline
trainer filters events by `embedding_source` to match its target network.

Legacy v1 events (no embedding metadata) are upgraded by
`migrate_rl_log_v1_to_v2.py`, which infers the source from `query_emb`
length plus the qwen3 cutover date (2026-04-14).

## Files

| File | Role |
|---|---|
| `rl_server.py` | aiohttp server, per-project routing, model-lifecycle endpoints, hub client |
| `retrieval_rl.py` | the live rerank of one search |
| `online_learning.py` | per-project online learning: scoring every arriving query before training on it (the prequential record), training rounds, the serving gate, per-project state files |
| `objective.py` | the training objective + input builder (one home: the offline trainer and the online learner) |
| `ranking_metrics.py` | NDCG@k / MRR@k and the bar (one home: `training/eval_harness.py` and the serving gate) |
| `rl_model.py` / `rl_model_v1.py` | the v2 network (default) / the v1 snapshot (`RL_ARCH_VERSION=v1`) |
| `offline_trainer.py`, `hub_event_loader.py` | offline training over launcher.db events read through the hub |
| `bundled_weights.py` | the ONE reader of `weights/manifest.json` (stdlib only) |
| (imported, not copied) | `rl_client.rl_logger` (`claude_mcp_servers/rl_client/rl_logger.py`), `rl_client.rerank_wire` (the `/cache_nodes` feature format) plus the stdlib-only `vco_lib.rl_training_targets`, `vco_lib.atomic` (every atomic write) and `vco_lib.log_setup` (logging setup) — one copy each; the image COPYs them from where they live (`tests/rl_reranker/test_image_sources.py` pins the COPY set) |
| `migrate_rl_log_v1_to_v2.py` | ports legacy JSONL events to the v2 schema |
| `db/` | the module's own launcher.db migrations (`rl_state`, `rl_weights_state`, …) |
| `scripts/` | maintainer training scripts over the frozen JSONL bake-off corpus (`RL_TRAIN_WORKDIR`, see `scripts/_workdir.py`) |
| `training/` | export → shard trainer → evaluation for the shipped weights (see "Training the shipped weights"; not in the image) |
| `vct-module.json` | the module manifest the launcher installs from |

## Tests

They run in the orchestrator's suite, under `tests/rl_reranker/`:

```bash
PYTHONPATH=.:claude_mcp_servers python -m pytest tests/rl_reranker -q
```

## Container build

The launcher builds the image when the module is installed or updated
(`install.method = "container_build"`): the same build the standalone compose
service (`infrastructure/docker-compose.yml`, service `rl_reranker`, profile
`rl`) runs. The build context is the CHECKOUT ROOT (the image COPYs the two
shared modules above from where they live); the root `.dockerignore`
whitelists what enters it. By hand, from the checkout root:

```bash
podman build --build-arg VARIANT=cpu  -f claude_mcp_servers/rl_reranker/Dockerfile -t localhost/vco-rl-reranker:dev-cpu  .
podman build --build-arg VARIANT=cuda -f claude_mcp_servers/rl_reranker/Dockerfile -t localhost/vco-rl-reranker:dev-cuda .
podman build --build-arg VARIANT=cuda --build-arg CUDA_BUILD=cu128 -f claude_mcp_servers/rl_reranker/Dockerfile -t localhost/vco-rl-reranker:dev-cuda .  # RTX 50
podman build --build-arg VARIANT=rocm -f claude_mcp_servers/rl_reranker/Dockerfile -t localhost/vco-rl-reranker:dev-rocm .
```

PyTorch's CPU / CUDA / ROCm wheels are mutually exclusive, so each variant is
its own image. The launcher picks the variant from the manifest's
`runtime.gpu_image_variants` and the host's GPU, and tags the image
`localhost/vco-rl-reranker:<module version>-<variant>`. The CUDA variant has two
builds, `cu126` (default) and `cu128` (RTX 50 and newer); the launcher asks
`python -m vco_lib.cuda_build` which one the GPU needs, labels the image with it
(`com.vibecodedtools.cuda_build`) and rebuilds the image at the next module start
when the GPU has changed.

## Running standalone

```bash
cd infrastructure && podman-compose --profile rl up -d rl_reranker
curl http://localhost:11450/health
```

Do not run it next to a launcher-managed RL module: both bind host port 11450.

## Weights

Trained checkpoints are bundled in `weights/`:

```
weights/manifest.json
weights/<profile>/<version>/rl_model_<profile>_<version>.pt
```

`manifest.json` lists, per embedding profile (`qwen3`, `arctic` — they ship
together), the versions present with their sha256 and the `current` one the
image serves (`null` = none ships: the server runs fresh weights and reports
`"model": "not trained"`). `bundled_weights.py` is its only reader; the image
build runs `python -m rl_reranker.bundled_weights verify` and fails on any
mismatch, and `tests/rl_reranker/test_bundled_weights.py` runs the same check
in the suite.

On first start the server copies the current checkpoint for the active profile
into `state/` as `rl_model_<profile>_<version>.pt` and never overwrites one
that is already there. It then serves that copy unless a local checkpoint has
earned its place (`rl_server.choose_local_checkpoint`): a checkpoint with no
training history (a fresh `rl_model_<profile>_local.pt`) or an older base never
shadows the bundled one; one with its own training on top of the current base,
or a newer base, is kept. Which local files count as the user's own is decided
by `vco_lib/rl_weights_ownership.toml`, the table the launcher's "Download
default weights" reads as well. Shipping new weights is a commit to `weights/`;
an orchestrator update then rebuilds the image.

## Training the shipped weights

`training/` (kept out of the image) holds the offline pipeline:

```bash
# 1. export: launcher.db (read-only) -> text-free float16 shards; FIELDS.md documents every field.
#    Each export is ONE user (a salted pseudonym) and keeps, per project, the newest
#    --max-events retrievals and citations (default 250000 each; "all" = everything;
#    env RL_TRAINING_MAX_EVENTS). Events are read page by page, never all in memory.
python -m claude_mcp_servers.rl_reranker.training.export --list-projects
python -m claude_mcp_servers.rl_reranker.training.export --out <dir> [--profile qwen3 --profile arctic]
# 2a. per-project: train + evaluate ONE project's own model (time hold-out + per-project rows)
python -m claude_mcp_servers.rl_reranker.training.shard_trainer train \
    --data <dir> --profile qwen3 --out <run dir> --version <semver> --per-project <project hash>
# 2b. global: train + evaluate one profile on every project (time hold-out + a held-out project)
python -m claude_mcp_servers.rl_reranker.training.shard_trainer train \
    --data <dir> --data <volunteer dir> ... --profile qwen3 --out <run dir> --version <semver>
# 3. leave-one-USER-out: required before any global weights ship
python -m claude_mcp_servers.rl_reranker.training.transfer louo \
    --data <dir> --data <volunteer dir> ... --profile qwen3 --out <run dir>
# 4. install global checkpoints into weights/ — refused unless BOTH profiles pass the bar on
#    every split, the data spans >= 3 distinct users, and the leave-one-user-out run passes
python -m claude_mcp_servers.rl_reranker.training.shard_trainer ship \
    --report <run dir>/report_qwen3.json --report <run dir>/report_arctic.json \
    --louo-report <run dir>/louo_qwen3.json --louo-report <run dir>/louo_arctic.json \
    --weights-root claude_mcp_servers/rl_reranker/weights
```

**What the model learns from** (`objective.py`, `LossConfig`; the server's
online rounds use the same objective). Only queries with a literal citation
train, and within a query only two kinds of candidate get a label:

- a node the agent was SHOWN (`shown_rank` in the retrieval event): 1 if
  literally cited, 0 if not — the agent saw it and did not use it;
- a candidate that was NOT shown but was literally cited (the agent reached
  it another way): its own label kind, `--unshown-cited-label` (default 0.5,
  weaker than a shown citation; 0 turns the kind off).

A candidate that was neither shown nor cited was never observable and gets no
label at all — it is never a negative. The answer-cosine target only breaks
ties (`--aux-weight`, default 0.1, always below the weakest positive label).
The loss is within-query only (listwise by default; `--lambda-rank` adds
pairs). The `v2r` network scores `cos(query, node)` plus a learned residual
whose last layer starts at zero, so training starts from exact cosine.

**How a run is judged.** The time hold-out is separated from training by a
purge gap (`--purge-hours`, default 24, `shard_trainer.DEFAULT_PURGE_HOURS`)
so one working session cannot sit on both sides. The epoch (and learning
rate) kept is the one that meets the two-legged bar on validation —
NDCG@10 at least 2% above cosine AND the cited node's MRR@10 not below
cosine's by more than 0.01 — and only then the best NDCG (`ranking_metrics.selection_key`).
On the hold-outs both legs are the live gate's rules: the NDCG gain's e-value
(`ranking_metrics.ndcg_gain_e`) and the MRR non-inferiority e-value
(`ranking_metrics.mrr_noninferiority_e`) must each reach 10 beside their point
estimates, a judged project row fails when its point estimate is below cosine's
(by more than the margin for MRR), and queries a served model answered (the
export's `rl_used`) carry the live gate's exposure weights (`exposure` module,
the plain-order exposure of the same project).
The unlock bar (`training/eval_harness.py`) applies both legs to every
required split: the time hold-out, the held-out project (global runs), and
every judged project's own row. A split is judged only from the serving
gate's own minimums on — 300 evaluated queries and 50 citing ones
(`eval_harness.MIN_SPLIT_QUERIES` / `MIN_SPLIT_CITED_QUERIES`); a smaller split
fails rather than passing on noise. The report also carries memorisation slices of the time hold-out:
queries whose cited node was never cited in training (`new_cited_nodes`),
those whose was (`seen_cited_nodes`), and queries from sessions never seen
in training (`new_sessions`). A gain that lives only on seen nodes is
memorisation, not ranking.

Shipped global weights are refused unless the training data spans at least
`ranking_metrics.MIN_GLOBAL_USERS` (3) distinct users AND every
leave-one-user-out fold passes the bar; per-project models are not affected
by that rule (and `ship` installs only global runs — a per-project run's
model belongs to that project, through the server's online learning or
`/reset`).

One held-out project cannot tell a model that transfers from one that
memorised which nodes of the training projects were useful (many nodes are
shared across projects through the shared KG). Check a design with
leave-one-project-out, and see what learning per project would give:

```bash
# one fold per project with >= 3000 queries; smaller judged projects stay out of every fold
python -m claude_mcp_servers.rl_reranker.training.transfer lopo \
    --data <dir> --profile qwen3 --out <run dir> [training options]
# online per-project adaptation from a cosine-equivalent start (and from each fold's network)
python -m claude_mcp_servers.rl_reranker.training.transfer adapt \
    --data <dir> --profile qwen3 --out <run dir> --base-report <run dir>/lopo_qwen3.json
```

To see what the SERVER's own online learning does on a project's real history,
replay the export through it (the same `ProjectLearner` the server drives:
rounds, the prequential record, the anytime-valid gate), per profile and project:

```bash
python -m claude_mcp_servers.rl_reranker.training.transfer replay \
    --data <dir> --profile qwen3 --out <run dir> [--project <hash> --min-queries 300 --min-cited 50 --error-budget 0.10]
```

It reports the events each project needs before its model is served, the
NDCG@10 gain over cosine and the cited-node MRR@10 of the searches served by
the model (scored when they arrive, before the model learns from them) with
how many of them cite a node, whether those served searches meet the bar on
their point estimates (`acceptance`), the whole prequential record, the
number of checks, and how often the gate stopped serving.

The `lopo` / `louo` / `adapt` commands take the `train` options (`--init none|cosine|<checkpoint>`,
`--l2sp`, `--entity-dropout`, `--arch v2r|v2|v1`, `--purge-hours`, the label and
loss options) and report MRR@10 of literally cited nodes next to NDCG@10.

## License

AGPL-3.0-or-later, as the rest of the orchestrator.
