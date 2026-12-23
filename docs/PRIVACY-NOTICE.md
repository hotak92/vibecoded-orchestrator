# Privacy notice — where your prompts go

VCO runs in the background of Claude Code. It cannot make a chat local: when you send a prompt, the model that answers it runs in that vendor's cloud and receives the prompt. This page says **which vendors can receive a prompt, and what stays on your machine.** It is separate from [telemetry](TELEMETRY.md), which is opt-in and off by default.

## The short version

- **Your prompt text leaves the machine** toward whichever model answers it — Anthropic (the default), or a third-party vendor you enabled through the model gateway.
- **Anything VCO injects into the prompt leaves with it.** VCO injects knowledge-graph titles and excerpts, code-graph definitions and callers, and context from files you edited or read. When an injected note excerpt travels in a prompt, that excerpt reaches the answering vendor too.
- **VCO's background jobs send text to a model too, without a prompt from you.** They write short summaries of your notes and code, and review each commit to keep the notes up to date. See [Background jobs](#background-jobs).
- **The knowledge graph and code graph themselves stay local.** The `knowledge/**.md` nodes, the Weaviate collections, the code graph and their embeddings are stored and indexed on this machine (embeddings are computed by the local model server). Their text leaves only as excerpts injected into a prompt you send, as the input of a background job, and — only if you opt in to [telemetry](TELEMETRY.md) — as the titles, embeddings and scores of the knowledge-graph entries a search returned, the cited titles, the answer-chunk embeddings and an unsalted hash of each answer chunk, the project name, session / task ids and the query length, with a keyed hash of a hardware identifier and your OS / Python / VCO versions. Query and answer text are never uploaded, and nothing from a code search (the code graph's names and file paths) is ever uploaded.
- **No vendor is contacted unless you enabled it.** A third-party vendor is reachable only when that vendor's own key resolves on this machine; without a key, nothing is sent to it. With a key, it receives the prompts for which you select one of its models, and it can also serve the background jobs when Claude cannot.
- **VCO does not promise that "nothing leaves the machine".** A prompt you send always reaches the model that answers it.

## Which vendor receives a prompt

The model that answers a given turn is the one Claude Code is pointed at. With the model gateway on (launcher → Services → Model gateway, and the VS Code panel in multimodel mode) the picker can include third-party models; with it off, only Anthropic is reachable.

| Provider | Reached via | Operator / home region |
|---|---|---|
| Anthropic (Claude) | Claude Code's native endpoint (`api.anthropic.com`) | Anthropic, United States |
| z.ai (GLM) | `claude-gw/glm-*` through the model gateway | z.ai / Zhipu AI — China and Singapore |
| Moonshot (Kimi K3.1 Pro) | `claude-gw/kimi/*` through the model gateway | Moonshot AI — China |
| Alibaba Cloud (Qwen4-Max) | `claude-gw/qwen/qwen4-max` through the model gateway | Alibaba Cloud (Qwen) — China and Singapore |
| DeepSeek | `claude-gw/qwen/*` through QwenCloud | DeepSeek, served through QwenCloud — China |

The region column names where each operator is based and where it processes by default. **Data residency is the provider's decision and can change**: consult the vendor's own privacy policy and terms for the current location, retention and training use. VCO does not control, and cannot vouch for, a third party's handling of what you send it.

## What is sent, and to whom

A request to a vendor carries whatever the answering client puts in it:

- the prompt text and the recent conversation context;
- tool results the client forwards — file contents you read, command output, search results;
- the VCO context injected into the prompt: score-gated KG titles and excerpts, and code-graph definitions and callers for the symbols in play.

That is the same trust boundary as any chat: a piece of a note that VCO injected into a prompt reaches the model answering that prompt. If that model is a third-party vendor, the excerpt reaches that vendor.

## Background jobs

These run on their own, apart from your chats:

| Job | What it sends | When |
|---|---|---|
| Note summaries | the text of a knowledge note | after a note is added or changed |
| Code summaries | the source of functions and classes | after a code-graph update |
| Commit reviewer | the commit's message and diff, and the notes and files it reads to update them | after a commit Claude makes |

Each uses Claude first, on your own account. When Claude is not available, a third-party vendor whose key you added can take over; the summaries can also fall back to the local model. OpenAI is used only after you turn it on.

To limit them:

- **Summaries on this machine only:** set `KG_SUMMARY_BACKEND=ollama` (the local model), or `skip` for no summaries. It covers the code summaries too, unless `CODE_SUMMARY_BACKEND` says otherwise. See [Configuration](CONFIGURATION.md).
- **No commit reviewer:** turn off the `post-git-commit-kg-sync` hook in the project's Hooks tab.

## What stays local

- `knowledge/**.md` knowledge nodes and the per-project and shared Weaviate collections that index them;
- the AST-extracted code graph and its collections;
- text and code embeddings, computed by the local model server (and the local code-embedding service), not by a cloud API;
- the launcher database, `vct-hub`, secrets in the OS keychain, and `~/.vct-secrets/`.

Notes and code are read to build the excerpts that a prompt carries and the input of the background jobs above. The databases and indexes themselves are never uploaded. If you turn on OpenAI embeddings, the text to embed goes to OpenAI.

## How to keep the prompt traffic on one vendor

- Keep the model gateway off (launcher → Services → Model gateway): the panel talks to `api.anthropic.com` only.
- Add no third-party vendor keys and pick only Claude models. The background jobs use a vendor's key whenever it is there, so not selecting its models is not enough.
- Turning a vendor's key off removes its models from the picker; a lane whose key does not resolve receives no definitions and is never called.

## Related

- [Telemetry](TELEMETRY.md) — the opt-in retrieval-training upload, off by default, and what it does not collect.
- [`templates/CLAUDE.md.template`](../templates/CLAUDE.md.template) — the per-project "Model routing" section the launcher renders when the gateway is active.
