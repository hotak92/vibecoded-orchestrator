# Telemetry

Telemetry is **opt-in and off by default. Nothing is sent unless both
switches below are on.**

## The two switches (both required)

| Switch | Where it lives | Who sets it | Checked |
|--------|----------------|-------------|---------|
| `VCT_TELEMETRY` (the **Telemetry** master switch) | the `VCT_TELEMETRY` line of the orchestrator's `.env`; an explicit off in the process environment (`VCT_TELEMETRY` or its alias `VIBECODED_TELEMETRY`) also turns it off | `install.py` asks once ("Enable telemetry uploads? [y/N]", default No; `--telemetry on/off`); afterwards the launcher's **Telemetry (master switch)** toggle (Preferences → Privacy, and Local data collection; the Telemetry page) or `vct-cli telemetry on/off` | before any upload: by the Stop hook in shell, before Python starts, and again by the uploader (`uploader._disabled`) |
| Per-category consent | `~/.vibecoded/config.json` (`rl_data` for retrieval training data) | the launcher's **Upload retrieval data…** toggle (Preferences → Privacy, and Local data collection; the Telemetry page's Consent rows) | when an event is created (only events of a consented category are ever queued), and again before upload |

The master switch has one resolver and one writer, `vco_lib/telemetry_switch.py`
(the launcher and `vct-cli` both run it; nothing needs a hand edit of the
`.env`). Its rule has three sources — `VCT_TELEMETRY` in the process
environment, the back-compat alias `VIBECODED_TELEMETRY`, and the LAST
`VCT_TELEMETRY=` line of the orchestrator's `.env` (an `export ` prefix and one
pair of quotes are allowed). Each says **on** (`true` / `1` / `yes` / `on`, any
case), **nothing** (absent, empty or blank) or **off** (anything else). An
explicit off anywhere wins: telemetry is on only when at least one source says
on and none says off. The writer changes only that one line (or appends it)
and keeps every other byte of the file.

The launcher cannot see the environment of the shell that starts Claude Code.
When the Stop hook finds `VCT_TELEMETRY` (or the alias) turning telemetry off
there while the `.env` turns it on, it records that in
`~/.vibecoded/telemetry_upload.status` (one line, `environment_off <variable>`;
no interpreter is started for it), and the Telemetry page and Preferences say
"Telemetry is turned off by your shell environment". The hook removes the file
in every other case, and an upload run removes it too.

The two are kept as defence in depth: the category consent decides what is
recorded for upload, the master switch decides whether anything leaves the
machine at all. Turning either off stops uploads. Events already queued stay
in `~/.vibecoded/telemetry.db` and are not sent while `VCT_TELEMETRY` is off.
Turning a category off deletes its queued events at once, unsent. Each grant
of a category records its time (`granted_at_by_category` in `config.json`),
and the uploader never sends an event queued before its category's current
grant: turning a category off and on again — or a backlog queued while the
master switch was off, before a re-grant — sends nothing from before.
**Installs upgraded from before v0.2.111**: a category granted without a recorded
time counts as granted from the start, and events queued after the update are
sent from the first upload. Rows queued before v0.2.111 are removed unsent: they
lack the envelope the server requires. Only events of an opt-in category are
ever uploaded: an event with no category (`session_start`) is removed with a
warning, whatever `VCT_TELEMETRY` says.

## When and how it is sent

After each Claude reply, the Stop hook `session-stop-telemetry-upload`
(`.sh` / `.ps1`) checks `VCT_TELEMETRY` without starting any Python. When it
is on and something is pending (the queue touches
`~/.vibecoded/telemetry.pending` on every enqueue; the upload removes it once
the queue is empty), it starts `python -m VCThelpers.telemetry` in the
background, holding none of the hook's input or output (the chat never waits
for it). That run posts the queued events in batches (at most 100 events and
4 MiB per request) to VCO's telemetry endpoint,
`https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/telemetry`, retries a
failed request up to three times, starts no new batch after 60 seconds, and
never runs twice at once. What did not go out stays queued for the next
reply. Its log is `.claude/logs/telemetry_upload.log` in the project.

The server atomically limits each `machine_hash` to **120 batches per fixed
one-hour window** (up to 100 events per batch); old counter rows are pruned.
Over the limit it answers **429** with `Retry-After` and stores nothing from
that batch. The uploader waits for a Retry-After of at most 16 seconds before
retrying; a longer cooldown ends the current bounded run instead of retrying
early. Either way the batch stays queued, without being bisected or dropped.

A batch counts as sent only when the server's reply confirms every event in
it (`accepted + rejected` equals the batch size); any other 2xx — a captive
portal's page, a redirect — is logged as a warning and the events stay
queued. Events the server receives but refuses (an unknown event type) are
reported in the log as a warning with the counts; they are not retried.
Nothing blocks the queue: an event too large for any request, one that is not
valid JSON (NaN), or one the server refuses on its own (413, a 400, or a row
its database refuses) is removed from the queue with a warning in that log —
a refused batch is halved until that event is found, and a run that removes
one on a 400 stops there, so a server fault costs at most one event per reply.
The server keeps events for 30 days, then deletes them.

Known limits: a computer suspended mid-upload for more than ten minutes lets a
second run start, and both may send the same events; and events carry no id
the server could deduplicate on, so a batch whose success reply arrives but
cannot be recorded locally is sent again.

To send to a different endpoint (for example a self-hosted copy of
`launcher/supabase/functions/telemetry`):

```bash
export VIBECODED_TELEMETRY_URL=https://my-staging.example/telemetry
```

If the endpoint answers 404 (a wrong URL), the batch is written to
`~/.vibecoded/telemetry_pending.jsonl` instead of being retried forever.

## What is sent

Today one producer queues events: the RL retrieval writer
(`claude_mcp_servers/rl_client/telemetry_writer.py`), and only with `rl_data`
consent. It queues two event types — `rl_retrieval` and `rl_citations`; their
contents are described in [RL retrieval telemetry](#rl-retrieval-telemetry--what-is-collected-and-what-it-means)
below. (`VCThelpers/telemetry/collector.py` also defines session, routing,
tool-usage and hardware events, each behind its own consent category; no
part of VCO records them today.)

Every event carries the same envelope, attached when it is queued:

- `machine_hash` — a keyed hash of a hardware identifier:
  `HMAC-SHA256(salt, network hardware address)`, where the salt is 32 random
  bytes generated once per install and kept in `~/.vibecoded/config.json`
  (`machine_hash_salt`, never uploaded). It is stable for this install, the
  address cannot be recovered from it by trying candidate addresses (as it
  could from the bare SHA-256 used before v0.2.111), and it cannot be matched
  with the machine id the licence check sends;
- `orchestrator_version`, `os_name`, `os_version`, `python_version`;
- `timestamp` / `created_at` — when the event happened and was queued.

No account, licence key, e-mail, query text, answer text or file content is
in an event, and nothing from a code search (`query_code_structure`,
`search_code_graph`, the code-graph hooks and CLI) is ever queued for upload —
their symbol names and file paths stay on your computer. Knowledge-graph entry
titles ARE sent, as you wrote them. Like any web request, the upload reaches
the server from your IP address; the telemetry table does not store it.

## Inspecting what is queued or parked

```bash
# Events parked after a 404:
cat ~/.vibecoded/telemetry_pending.jsonl | jq .

# Or via the launcher CLI (built from launcher/tools/vct-cli/); works with
# the launcher closed, prints {path, exists, count, unparsed_lines, events}:
vct-cli telemetry pending
```

`vct-cli telemetry status` shows the master switch (`{on, source, env_file}`),
not the pending events. The queue itself is the SQLite file
`~/.vibecoded/telemetry.db`.

Each line of the pending file is one event. Safe to delete or hand-edit at
any time.

## Disabling telemetry

The `.env` written by `install.py` defaults to `VCT_TELEMETRY=false`.
To turn telemetry off after opting in, turn off **Telemetry (master switch)**
in the launcher (Preferences → Privacy, or the Telemetry page) or run
`vct-cli telemetry off`; either rewrites the `VCT_TELEMETRY` line of the
orchestrator's `.env`, and nothing is uploaded from the next Claude reply on.
Events already queued stay in `~/.vibecoded/telemetry.db`, unsent (the
Telemetry page's **Clear queue** deletes them). Turning off the upload toggle
also stops uploads, and deletes its queued events at once, unsent.
`VCT_TELEMETRY=false` (or `VIBECODED_TELEMETRY=false`) exported in your shell
turns telemetry off for the Claude Code sessions it starts, whatever the
`.env` says. Both the hook and the uploader fail closed: any value other than
`"true" / "1" / "yes" / "on"` is an explicit off.

## RL retrieval telemetry — what is collected and what it means

The RL retrieval reranker (`claude_mcp_servers/rl_reranker`, part of the orchestrator since v0.2.106) records retrieval events locally (below) and, with upload consent, also queues them for the upload described above. This section documents its data posture.

**What is uploaded on consent.** With `rl_data` consent and `VCT_TELEMETRY` on (see [the two switches](#the-two-switches-both-required)), each knowledge-graph search queues an `rl_retrieval` event and each scored answer an `rl_citations` event; a code search and its citations are never queued (`telemetry_writer._is_code_task` — by task type and source collection). A retrieval event carries the **query embedding** (`query_emb`), the query's length, and per returned knowledge-graph entry: its **title**, its node and linked-context type names, its **embedding vector** (`emb`) and those of its linked context (`linked_embs`), and its scores and rank; of the event's diagnostics only the allow-listed numbers and flags (`telemetry_writer.UPLOAD_EXTRAS`) — never a string the user wrote. A citation event carries, per title, whether the answer cited it and its cosine similarity to the answer, plus the answer-chunk embeddings and an unsalted hash of each chunk (a hash someone holding a guessed chunk text could confirm) and the reason the monitor fired. Both carry the project's name, the session and task ids, the task type, and which embedding model produced the vectors. The raw query **text and the answer text are not uploaded**. What ships are the numeric vectors, the titles and the outcome labels used to train the reranker, plus the envelope above.

**Why "no text" is not the same as "no content".** Embeddings are mathematically derived from your text; approximate reconstruction of content is possible in principle (embedding inversion). So this doc does not claim the upload is content-free. It is content-*reduced* — the exact wording, code, and node bodies never leave the machine — but a vector is a lossy projection of the text it came from, not a random token.

**Retention.** The local RL corpus is **bounded**: a client-side prune keeps it from growing without limit, and the hub exposes a prune route for explicit cleanup. Nothing accumulates on disk indefinitely.

**What the reranker container keeps (v0.2.106, only for projects with RL scoring turned on).** RL scoring is opt-in per project; for a project where it is off, no citation event is sent to the container. For a project where it is on, the container keeps that project's not-yet-trained citation events — the same frozen vectors the event carries, the training targets and literal-citation flags, the time; no text — in `<container state>/projects/<project_id>/online_<profile>.npz`, next to the project's model and a small `online_<profile>.json` with the counters and the check count. A query leaves the queue once it has been trained on (normally within the next round or two) or dropped; at most a few thousand queries wait per project. The same `.npz` holds the project's prequential record: for every query since the current model was put in place, six ranking figures (NDCG@10 and cited-node MRR@10 of the model, of plain cosine and of the search order) and whether the model was served for it — no vectors, no text, about 25 bytes a query; it is cleared when the model is replaced. The container also writes the project's check result (counters, the record's NDCG/MRR figures, the last check's confidence bounds and what the served searches got, no vectors) to the `rl_online_state` row of the module database for the launcher's RL panel. Nothing of this leaves the machine.

**Opt-outs (two levels, two axes).** Both **local logging** and **online training** can be disabled independently, at either the **global** level or **per-project**:

- **Global** — launcher **Preferences** (global RL prefs). Applies to every project unless a project overrides it.
- **Per-project** — the project's settings. Overrides the global default for that one project.

The **local-logging opt-out also skips the embedding COMPUTE**, not just the write — when local logging is off, the embedding is never computed in the first place, so there is no vector on disk and no CPU/GPU spent producing one. Turning online training off (while leaving local logging on) keeps the local corpus for your own inspection. Neither of these controls uploads: those are governed by the two switches at the top of this page.

Local logging is **opt-out**, gated by `RL_LOCAL_LOGGING_DISABLED` (per-project) and `RL_LOCAL_LOGGING_DISABLED_GLOBAL` (machine-wide) — either truthy disables collection for the scope.

### What a logged event carries (local corpus)

The local corpus is written to the `rl_events` table in `launcher.db` by `vct-hub` (the single writer; the POST is soft-fail with no JSONL fallback). Two event types pair on a shared `task_id`:

- **Retrieval event** — the `query` embedding, and per retrieved node: the node embedding, the embeddings of the node's linked/near-chunk context (the matched chunk's neighbours, packed nearest-first), the node type and linked-type names, the matched-chunk indices, and the pre-rerank base score kept separate from any rerank score.
- **Citation event** — the training label: per-title cosine sims computed against the answer, a `literal_cited` boost, the answer-chunk embeddings (`answer_chunk_embs`, rounded) plus a `sha256[:16]` hash per chunk (`answer_chunk_hashes`) for cross-slot dedup, and a `soft_label` flag (with `fire_reason: soft_terminal`) for labels derived from a below-terminal-floor answer window that would otherwise be dropped.

Every event is tagged with its embedding **space** — `embedding_source` / `embedding_dim` / `embedding_model` — in both the payload and denormalized columns, so events from different embedding models never mix in training.

Since v0.2.107 every stored vector is a compact string — `"f16:"` followed by the base64 of its little-endian half floats (`vco_lib/rl_vector_codec.py`) — instead of decimal JSON numbers: about a third of the bytes, at the float16 precision the trainer keeps anyway. The trainer's loader decodes both forms, so rows written earlier still train. A retrieval found by the hooks' background cache warmer is not written until a later hook actually shows it; it is then written under the session that saw it.

### Dual-embedding write + log (two nets, one search)

When enabled, a single search collects a training example in **two** embedding spaces at once, so a per-model reranker can be trained for each. Three independent per-project toggles, all default off.

> **Enable these in the launcher, not by hand.** The canonical channel is the launcher's per-project **Dual embedding / RL logging** panel (`DualWriteFlagsPanel`). It writes the choices into `launcher.db` (`module_settings`), which is the single source of truth. On every install/update run — and whenever you toggle a checkbox — the launcher **projects** those DB values into `.claude/settings.json` and `.claude/env` as the env vars below. **Do NOT set these env vars by hand**: `config_projection.py` re-derives all three from the DB on every update and overwrites any manual edit (a hand-set value is silently reset on the next update). Editing `launcher.db` via the panel is the only setting that survives.

The projected on-disk env representation (read by the indexer / RL telemetry path — informational, not the thing you set):

- `DUAL_EMBEDDING_WRITE_ALL_SLOTS` (DB: `orchestrator-core / dual_embedding_write_all_slots`) — the KG write embeds each chunk into every configured text slot (not just the active one), so the second slot's named vectors stay populated for retrieval.
- `DUAL_RL_LOG_ENABLED` (DB: `vct-rl-reranker / dual_rl_log_enabled`) — emits a **second** retrieval + citation event in the other slot's space, on a slot-suffixed `task_id` tagged with that slot's `embedding_source`. **Depends on** dual-write: the panel force-enables dual-write when you turn this on, and disabling dual-write turns this off (the DB can never hold the incoherent log=on/write=off pair).
- `DUAL_EMBEDDING_ARCTIC_SECONDARY` (DB: `orchestrator-core / dual_embedding_arctic_secondary`) — adds `snowflake-arctic-embed2` (the `arctic2_embed` named vector) as the secondary slot alongside the active model. **Independent** of the other two (no dependency either way).

> **One-time migration (v0.2.88):** `DUAL_EMBEDDING_ARCTIC_SECONDARY` used to be env-only (no DB backing, no panel toggle) — it survived updates only by being unknown to the projection. It is now a normal projected key, so the launcher DB is the source of truth. **If you previously enabled it by hand-editing `.claude/env` or `.claude/settings.json`, it will read OFF after this update** (the DB default is off, and the DB now wins). Re-enable it ONCE via the panel — the toggle then persists across all future updates.

**Rows stored before a secondary was turned on are backfilled once** (since v0.2.106). When a secondary slot is enabled, the rows already in the project's KG, the shared KG it writes and the development collection get that slot's vector in the background, by VCO's background owed-work worker (it embeds only the missing rows, without walking the tree) or by the next whole-tree sync (`kg-sync --all`: launcher Sync, an update). Only rows without the vector are embedded, with the secondary's own model; every other vector is kept and searches keep working meanwhile. A row the secondary refuses whole is re-laid for every model as finer rows (embedded first, replaced after). Completion is stamped per collection and slot in `.claude/state/kg-secondary-backfill.json`, so later syncs embed nothing for it. If the secondary does not answer, nothing is embedded or scanned; the work stays owed as the auto-retryable ledger row `kg_secondary_backfill_pending` and is retried later. A write that could not embed the secondary, or a process writing with it switched off, makes the stamp stale, so the next whole-tree sync fills the missing rows. Turning a secondary off clears no vector; turning it on again fills only the rows that lack it.

`DUAL_EMBEDDING_WRITE_ALL_SLOTS` and `DUAL_RL_LOG_ENABLED` must both be truthy for a dual (other-slot) event to be written. Chunk boundaries always follow the **active** model's own preset — dual-write never lowers the active slot's chunk fidelity. When a model of the row's vector set refuses a chunk (the local model server refuses an over-window input, never cuts it) — the active model or a secondary whose `num_ctx` is smaller — the writer splits that chunk at the best boundary near the middle (paragraph, sentence, line, space) and stores the pieces as consecutive rows, each embedded whole by every model, until every model accepts every piece (since v0.2.106; a secondary used to embed only a bounded leading sub-window, and the first split-on-refusal build averaged its piece vectors into one). No stored vector is an average, every character reaches a vector, and a document embed records no truncation. A search query is the one input that is still cut to a leading window when the runner refuses it, and that is tagged locally — a slot is tagged exactly when less text was sent than it was given. A `prompt_eval_count` pinned at the window is not a truncation verdict: it means the window was **filled** — an exact fit and a truncation produce the identical number.

The truncation fact is persisted on **two** surfaces:

- the Weaviate chunk row, which persists the complete record as `truncated_slots` (every configured slot, the active one included, that was sub-windowed) alongside `truncation_measured_slots` (the slots that row can answer for; an absent slot reads UNKNOWN, never False) — with the frozen back-compat `secondary_truncated_slots` view derived from it, and
- the per-node `emb_truncated` field on the dual-log (other-slot) retrieval event itself (`rl_events`, schema v4) — so truncated-vs-full secondary vectors can be partitioned from the RL event **alone**, with no Weaviate join.

`emb_truncated` is **tri-state**: `true` / `false` when the event knows the state (an explicit `false` is a real full-fidelity answer), and **absent = `unknown`** — for every event recorded before schema v4, for other-slot vectors that were backfilled on the fly at retrieval time, and for active-slot events, which carry no persisted truncation state. Readers resolve the state with `resolve_emb_truncation_state` (`rl_client/rl_logger.py`); a missing field must never be read as "not truncated", because the historical corpus predates the field and the actually-truncated rows are exactly the ones that would otherwise poison secondary-slot training. What training does with `unknown` rows is a trainer-side decision. A single-slot (non-dual) install keeps its single-model chunk sizing byte-for-byte.

### Payload-size guard (drop priority)

Before a POST, the event is measured against `RL_HUB_PAYLOAD_MAX_BYTES` (default ~15.3 MiB, just below the hub's explicit 16 MiB body limit on the ingest route). This is a pathological-case backstop — normal events never approach the cap. If an event exceeds it, only the optional heavy fields are dropped, in a fixed priority: per-node `linked_embs` (whole-field) first, then `answer_chunk_embs`. The **core label fields and core net inputs (`query_emb`, each node's own `emb`) are never dropped** — an event still over the cap after both trims is posted anyway and the resulting 413 is logged at WARNING, so label loss is never silent.

### Answer privacy

The answer **text is never stored** — not in the citation event, not anywhere on disk. Only the answer-chunk **embeddings** (one-way, lossy) and their **hashes** (one-way) are persisted, so labels can be re-derived for a second embedding space or a retuned formula without keeping the answer. As with query embeddings, an embedding is a lossy projection of the text, not a random token — this is content-reduced, not content-free.
