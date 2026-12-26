---
title: Orchestrator Hook System
type: concept
tags: [mid-level-architecture, vibecoded-orchestrator, hooks, automation, workflow]
created: 2026-04-27T18:30:00Z
updated: 2026-12-16T12:00:00Z
status: active
---

# Orchestrator Hook System

The hook system is the orchestrator's nervous system. By intercepting Claude Code lifecycle events — session start, tool use, file edits, compaction, stop — hooks turn Claude Code into an automated workflow engine with security enforcement, knowledge-graph sync and context preservation built in.

[[implements::Agentic Workflow Patterns]] [[uses::Claude Code]] [[relatedTo::Orchestrator Context Management]] [[relatedTo::Orchestrator Security]]

## Overview

Hooks are shell scripts (with a few Python helpers) registered in `.claude/settings.json`. Each hook binds to a lifecycle event and optionally a tool-name matcher. Blocking hooks (exit non-zero) can abort an operation; non-blocking hooks run in the background or fire-and-forget. Claude Code exposes ~20 distinct hook events; the orchestrator wires the most useful ones for autonomous workflow:

- **Security enforcement** — scan commands before execution, scrub credentials
- **Knowledge sync** — push edited KG/doc/code files to Weaviate automatically
- **Context preservation** — save state before compaction, reinject after
- **Token accounting** — for CONTEXT management, not cost: the model gateway keeps the per-chat ledger (`<vct-state-dir>/metrics/gateway-usage.jsonl`, served at `/usage`). The Stop-hook cost tracker that used to write `~/.claude/metrics/costs.jsonl`, and its `cost-summary` CLI, were removed in v0.2.95 at the owner's request — no price is recorded anywhere.
- **Quality gates** — validate agent output before marking tasks done
- **Developer experience** — auto-format Python, type-check, compile-check

## Architecture

```
User action / Claude turn
        |
        v
[UserPromptSubmit]      — may inject diff context, show reminders
        |
        v
[PreToolUse]            — security scan, logging, KG / code-graph context injection
        |
   Tool executes
        |
        v
[PostToolUse]           — sync KG, lint, type-check, credential scan
        |
        v
[Stop / StopFailure]    — end-of-turn drains, notification
```

Compaction path:
```
Context nearing limit
        |
[PreCompact]            — save git status + recent files, prune stale context
        |
   Compaction runs
        |
[PostCompact]           — log event, desktop notify
        |
[SessionStart compact]  — reinject CONTEXT_STATE + commits + plan + snapshot
```

## Hook Inventory

### SessionStart — matcher: startup

**check-no-fork-bomb.sh**
- Guards against a recursive hook-spawn pattern before any container/service work runs.

**ensure-containers.sh** (background)
- Checks Podman/Docker container health for Weaviate, the local model server, code-embedding service.
- Starts any stopped containers via `podman-compose up -d` or `docker compose up -d`.
- Non-blocking — runs in background so it does not delay the first prompt.

**verify-container-ports.sh**
- Confirms the expected service ports (Weaviate, the local model server, code-embed) are reachable.

**ensure-code-embed-service.sh** (background)
- Checks if the code-embedding FastAPI server (port 11440) is up; starts it if not.

**session-start-ensure-hub.sh**
- Ensures the detached `vct-hub` config-resolver service is running.

**session-start-kg-loader.sh**
- Prints key KG resource paths (CONTEXT_STATE.md, active plan file, knowledge/ root).

**embedding-failures-surface.sh**
- Surfaces any queued embedding/sync failures from the last session so they are visible at startup.

**context-size-check.sh**
- Counts lines in `.claude/CONTEXT_STATE.md`; warns to stdout if line count exceeds a threshold.

**session-worktree-reap.sh** (every SessionStart source, background; v0.2.107)
- Removes isolated agents' worktrees VCO created — the reap point SubagentStop cannot be, because it also fires on an interim stop: an UNCHANGED one after 7 idle days (not when its chat ends — the chat may be resumed), and a kept lane whose commits are merged into the main checkout's current branch and whose `git status` is clean (ignored files aside), with the branch VCO created for it (`git branch -d`). Never a worktree of the starting session, an adopted (`--existing-path`) one or the user's own folder; every condition is re-checked right before `git worktree remove` (no `--force`), and any doubt — a `git worktree lock`, a process whose cwd is inside it (or a failed read of that), a git failure, a detached main checkout, a record that does not match — keeps it. On Windows no process's working folder can be read, so Windows' own lock is the in-use check there: the folder is renamed aside and straight back (refused while a process works in it, and nothing is deleted) before the plain `git worktree remove`; a refusal at either step keeps the worktree, its branch and its record for the next session start. Decisions are logged to `.claude/logs/worktree-guard.jsonl`.

**merged-worktree-reminder.sh** (SessionStart startup, blocking; v0.2.114)
- Lists the git worktrees of the project and its enabled code folders whose branch is already merged into the main checkout's current branch or the remote-tracking default branch, has at least one commit of its own (from the branch reflog), is clean, unlocked and not in use (the same in-use probe the reaper calls), and is not owned by `session-worktree-reap` — with the exact `git -C <main> worktree remove <path>` and `git -C <main> branch -d <branch>` commands. It never deletes anything and never uses the network (it reads the refs already there; a squash-merged branch is not detected). Ignored files that are not in the generated-paths table (e.g. `.env`) are named (at most 5 plus a count) and that worktree gets no remove command: check them with the user first, since git deletes ignored files with the worktree. The text is capped at 1 500 characters and 5 worktrees plus a count.

### SessionStart — matcher: compact

**compact-context-reinject.sh**
- Lost-In-The-Middle (LITM) ordering: places critical info at start and end of reinject payload.
- START: `.claude/CONTEXT_STATE.md` (current task state, uncapped — most critical).
- MIDDLE: active plan file (~30 lines max), recent 8 git commits.
- END: `.claude/context/pre-compact-snapshot.md` (pre-compaction state, 50 lines max).

**kg-update-nudge.sh**
- Re-evaluates the accumulated-work-unit counter so a deferred KG-write nudge survives compaction.

### PreCompact — matcher: auto

**pre-compact-save.sh**
- Captures `git status`, `git diff --stat`, and recently modified files.
- Writes snapshot to `.claude/context/pre-compact-snapshot.md`.

### PostCompact

**post-compact.sh**
- Appends compaction event to `~/.claude/metrics/compactions.jsonl`.
- Sends desktop notification via `notify-send`.

### UserPromptSubmit (blocking)

**user-prompt-submit-reminder.sh**
- Injects workflow reminders into context (e.g., "check CONTEXT_STATE first").

**diff-context-inject.sh**
- First prompt of session reads CONTEXT_STATE.md in full.
- Subsequent prompts compute a section-level diff and inject only changed sections.
- Achieves 70-90% token savings on repeat prompts in a long session.

**kg-update-nudge.sh**
- Accumulates work units (output tokens + intake + edits) and nudges toward a KG write once the threshold is crossed.

**agent-skill-keyword-suggest.sh**
- Surfaces relevant agents/skills when the prompt's keywords match a bundled capability.

### SubagentStart

**subagent-start-kg-inject.sh**
- Keeps the V52-L.1 filesystem snapshot the SubagentStop reconciler diffs against — for agents WITHOUT their own worktree (an isolated agent is reconciled from its worktree's git state). (v0.2.101: the KG-injection half was retired — a SubagentStart payload carries no prompt text, so its query could never fire. v0.2.102: `subagent-start-suggest.sh` was retired for the same reason. KG context AND agent/skill suggestions for subagents are injected PARENT-side by `agent-brief-kg-inject.sh` below.)

### SubagentStop (blocking)

**subagent-stop-reconcile.sh** / **stop-drain-citations.sh** (async)
- Reconciles subagent output in a DETACHED job (v0.2.102): marks an unchanged worktree a reap candidate and a changed one kept (never removed at SubagentStop — it also fires on an interim stop; `session-worktree-reap` removes them at SessionStart, v0.2.107), credential-scans what the agent changed (its own worktree when it had one, else the shared-tree snapshot diff, recorded as unattributed), syncs the shared tree's changed `knowledge/**` and `docs/**.md` files to the KG (a worktree's files are indexed when its work is merged; code reaches the code graph only through the commit that moves the main checkout's HEAD), and files alerts for the PARENT. The citation drain scores the RL citations staged by the subagent's injections against the subagent's own transcript (`agent_transcript_path`).

### SessionEnd

**stop-drain-citations.sh** (synchronous, timeout 5; v0.2.102)
- The main chat's end: records it, then scores the session's pending RL citations with the terminal and soft-label floors in a DETACHED drain. RL citations have no scoring deadline — a citation below the full token gate waits for its own chat to end and is scored against that chat's transcript only. A file is removed before then only when provably abandoned (`RL_CITATION_ABANDONED_DAYS`, default 7, and no live owner), scored first or logged as unscored.

### PreToolUse

**pre-tool-use.sh** (matcher: `*`)
- Hosts the security layers (SSRF guard, shell-injection scan, Build Anchor + file backup). See [[Orchestrator Security]]. (v0.2.101: its Read/Grep code-graph branches and the pre-Edit/Write KG suggestion were retired — the dedicated router wrappers below own injection now, so this hook spawns no KG/code-graph subprocess.)
- Historical note (v0.2.77 9-bis): this hook previously wrote every tool call to a `.claude/logs/toucan_dataset.jsonl` "TOUCAN dataset" log. That collector had zero consumers (never wired into RL training — RL training data lives in `launcher.db rl_events` + the citation drain), so it was retired to drop the per-tool-call I/O.

**SSRF guard** (inside `pre-tool-use.sh`, matcher: `*`, acts on `WebFetch`)
- Inspects `WebFetch` target URLs and blocks private/internal addresses unless whitelisted (Weaviate 8081, local model server 11435, code-embed 11440, Gradio 7860).

**Shell injection scan** (inside `pre-tool-use.sh`, acts on `Bash`)
- Blocks fetch-piped-to-shell patterns (`curl|sh`, `eval $(curl …)`, `base64 -d | sh`), then delegates to `bash_security.py` (a flat list of ~24 regex rules covering disk-destroy, credential exfil, secret-file reads, world-writable chmod, remote installs, reverse shells, etc.).

**pre-vercel-token-guard.sh** (matcher: `Bash`)
- Blocks Bash commands that would echo or leak a Vercel deploy token.

**lean-ctx-rewrite.sh / lean-ctx-rewrite.ps1** (matcher: `Bash|PowerShell`)
- Compresses ONLY the single simple commands on the shared allow-list `_lib/lean-ctx-allowlist.txt` (package installs, image pulls, downloads, test/build runners) — everything else runs raw: loops, pipes, chains, redirects, `git`, unknown commands, and credential-bearing commands (SEC-RAW). An allow-listed command is rewritten to the `_lib/lean-ctx-tee.{sh,ps1}` wrapper, which tees the FULL raw output to `.claude/state/lean-ctx-tee/<ts>.log` (TTL-swept, default 168 h) and ends the compressed output with a pointer line naming that file — compression is lossless (v0.2.101). Scrubs sensitive environment variables before any subprocess; graceful no-op when lean-ctx is not installed; commands starting with `lean-ctx` step aside (per-call `bypass`, no double-wrap).

**Context injection wrappers (v0.2.101 redesign)** — `pre-bash-context-inject.sh` (matcher: `Bash|PowerShell`, ONE handler since v0.2.110 — it checks the command against `_lib/command-prefilter.txt` before starting any Python, so a non-candidate command exits at once), `pre-edit-context-inject.sh` (`Edit`), `pre-write-context-inject.sh` (`Write`), `grep-context-inject.sh` (`Grep`), `agent-brief-kg-inject.sh` (`Agent|Task`), and PostToolUse `read-context-inject.sh` (`Read`).
- All six are THIN wrappers around one Python router (`claude_mcp_servers/scripts/hook_context_router.py`; pure decision core in `vco_lib/inject_intent.py`): the wrapper pipes the hook payload to `hook_context_router.py <surface>` and envelopes whatever it prints. The router classifies Bash commands (READ/EDIT/SEARCH/MECHANICAL — mechanical spawns no producer), builds queries ONLY from target paths/symbols (never command or `new_string` text), applies the per-surface score-floor/tier table (titles-only below 0.85, floors 0.70–0.75), runs exact code-graph `structure callers` lookups instead of semantic code search (with an indexed-revision stamp that silences the leg on pinned `git show <rev>` reads, and a same-language identity check), dedupes through the shared seen-store files, enforces a 2 500-char per-injection cap and a 6 000-char per-turn budget (`prompt_id`-keyed), and caches under `.claude/state/query_cache/` (`kgi`/`cgi` namespaces) where an EMPTY result is never cached. Kill switch: `VCO_INJECT_PROFILE=off`. The retired `VCT_BASH_KG_THRESHOLD_CHARS` threshold was replaced by the classification.
- `agent-brief-kg-inject` emits a PreToolUse `updatedInput` envelope (every original field echoed, only `prompt` extended, never a `permissionDecision`); `pre-edit` keeps its per-file replay cache (router output replays through current seen-state with no spawn). RL continuity: KG legs carry `--injection-profile` + per-surface `--task-type`; the pre-bash wrapper keeps the `bash_task_*` state file + `pre_bash` outcome event for classified commands (intent/targets/symbols in the payload; one event per tool call — the router's per-call claim also covers a stale second registration).


### PostToolUse (non-blocking)

**post-file-edit.sh** (matcher: `Edit|Write`)
- Routes edited files to the appropriate sync pipeline:
  - `knowledge/**/*.md` → `sync_knowledge_graph.py` → Weaviate KG collection
  - `docs/**/*.md` → development docs collection
  - code files → the end-of-turn edit reminder only. Since v0.2.107 the code graph follows commits of the main checkout: the `Stop`/`SessionStart` hook `stop-codegraph-drain.sh` runs the HEAD catch-up when HEAD moved; worktree edits are never indexed (they arrive with the merge).
- Runs duplicate detection periodically.

**post-tool-use-async.sh** (matcher: `*`, async — the ONE async PostToolUse registration, v0.2.101)
- Dispatcher for every background PostToolUse concern. Reads the hook payload once, routes it by `tool_name` to the unchanged per-concern scripts and runs them concurrently, guaranteeing silence: child stdout is discarded and child stderr / non-zero exits condense to one line per failure in `<VCO metrics dir>/post-tool-use-async.log`, so a tool call can no longer write up to three `async_hook_response` transcript records (measured pre-fix: 700k records / 462 MB in one transcript).
- Routes: `Edit|Write` → **post-edit-outcome.sh** (edit-outcome telemetry for the RL retrieval pipeline) + **kg-summary-generator.sh** (background summary refresh of `knowledge/.node_formats.json` for knowledge-path edits — its own path validation is the gate; see [[KG-Summary Generation Pipeline — Backend Ladder]] for backend selection); `Bash` → **post-bash-context-record.sh** (bash-outcome telemetry) + **post-git-commit-kg-sync.sh** (commit-review agent, behind a `git commit` command-prefix gate reproducing the retired `if: Bash(git commit *)` key); `mcp__weaviate-kg__store_knowledge_node` → **kg-summary-generator.sh**; every tool → **kg-update-nudge.sh** (work-unit bookkeeping so the next-prompt nudge fires at the right threshold).
- Per-sub-hook on/off survives the merge: a stem listed in `VCO_ASYNC_DISABLED_HOOKS` (`<project>/.claude/env`, comma-separated — the lean-ctx knob's own channel, written by the launcher Hooks tab's sub-hook checkboxes via `set_claude_env_value`) is skipped by both siblings, and a disable parked before the merge is carried into that key by the bundle update (a failed carry write defers as `async_subhook_disable_carry_failed` and keeps the parked bytes protected until it lands).
- Pre-v0.2.101 these six scripts held eight individual async registrations; those are declared retired (event-scoped to PostToolUse, async-only) in `vco_lib/hook_retirements.py`, so an existing install loses them at the next bundle update while the nudge's SYNC UserPromptSubmit / SessionStart(compact) registrations survive.

**py_compile** (inline `python3 -c`, matcher: `Write`)
- Compile-checks a Python file immediately after it is written, surfacing syntax errors.

**post-tool-security.sh** (matcher: `Edit|Write`)
- Scans written file content for credential patterns. Logs findings to `.claude/logs/security-scan.jsonl`. Non-blocking — informational only.

**post-bash-file-sync.sh** (matcher: `Bash`)
- Closes the CLI half of the sync gap: a file written from a shell command (`cat > knowledge/x.md <<EOF`, a heredoc, `sed -i` on a docs page, `cp` into a source tree) never reached Weaviate, because `post-file-edit.sh` is registered on `Edit|Write` only.
- The command is parsed for the paths it wrote, and each one goes through the SAME routing home (`_lib/route-touched-path.sh`) that the Edit/Write hook uses, so a CLI write syncs identically. A pure-shell prefilter rejects the routine commands (`ls`, `git status`, a redirect to `/dev/null`) with no subprocess at all.
- Writes an interpreter performs from its own source text (`python - <<EOF`, `patch`, `git checkout --`) cannot be recovered from the command string; for `knowledge/` and `docs/` those are caught by a bounded, watermarked mtime scan of those two directories.

### ConfigChange

**config-change-audit.sh**
- Logs `.claude/settings.json` modifications to a JSONL audit trail.

### Stop

**notify-stop.sh**
- Desktop notification via `notify-send`.

**session-stop-telemetry-upload.sh** (async; v0.2.111)
- Uploads the consented telemetry queue (`~/.vibecoded/telemetry.db`) to the `/telemetry` edge function by spawning `python -m VCThelpers.telemetry` DETACHED (holding none of the hook's stdio). Gated in shell before any Python starts: `VCT_TELEMETRY` must be on (the process env and the orchestrator's `.env` both count; an explicit off in either wins — an environment off over a `.env` on is recorded in `~/.vibecoded/telemetry_upload.status` for the launcher) and the pending marker `~/.vibecoded/telemetry.pending` must exist (the queue touches it on enqueue; the upload removes it once the queue is empty). Per-category consent (`rl_data` in `~/.vibecoded/config.json`) is checked when events are queued and again before upload. The run is single-flight and bounded (no new batch after 60 s); its log is `.claude/logs/telemetry_upload.log`.

### StopFailure

**stop-failure-notify.sh**
- Sends urgent desktop notification (different urgency level than normal stop).
- Appends a failure record to `failures.jsonl` in the metrics directory (default `~/.vct/metrics`).
- A subagent that dies on a provider error is recorded as stopped and unfinished; `agent-alerts-deliver` tells the chat, and again after a compaction or in a new session, until the agent answers again or the printed command takes it off the list.

## Hook Source Layout

The source-of-truth for all hook scripts is `templates/hooks/*.sh` (and their `.ps1` Windows siblings). The `.claude/hooks/` directory in any installed project is rendered from these templates at install time — it is not an authoritative source. When reading or referencing hook code, use `templates/hooks/*.sh`.

## Python Environment (venv) Resolution

The hooks that call Python helpers (`stop-codegraph-drain.sh`, `kg-summary-generator.sh`, the injection wrappers' `hook_context_router.py` spawn) need a Python interpreter from the orchestrator venv. The resolution order is:

1. `$VCT_PYTHON` / `$VCT_VENV` — explicit override (highest priority).
2. `$REPO_ROOT/.venv/bin/python` — top-level venv layout (installs where `install.py` creates `.venv` at the install root).
3. `$REPO_ROOT/claude_mcp_servers/.venv/bin/python` — fallback layout (installs that placed the venv inside `claude_mcp_servers/`).
4. Windows path variants of the above (`.venv/Scripts/python.exe`).

Checking the top-level `.venv` first keeps code-graph and KG-summary updates working on installs that no longer keep the venv under `claude_mcp_servers/`.

## MCP Lifecycle — SIGHUP Env Reload

MCP server processes register a `SIGHUP` handler that calls `sys.exit(0)` (clean exit). Claude Code's MCP supervisor respawns any process that exits cleanly, picking up the latest env from `~/.claude.json` on restart. The launcher's file watcher on `.claude/settings.json` (debounced) dispatches the SIGHUP automatically whenever the file changes, and a "Reload MCP env" action in the launcher dispatches it on demand. The handler degrades to a no-op (the MCP keeps working, just without auto-reload) when the helper module is unavailable.

## Hook Discipline

Every shell hook in `templates/hooks/*.sh` carries:

1. **Env-scrub block** at the top — strips `SUPABASE_KEY`, `GITHUB_TOKEN`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AWS_*`, `TELEGRAM_BOT_TOKEN`, `DATABASE_URL`, etc. before any subprocess inherits the environment.
2. **VCT_DISABLE_HOOKS escape hatch** immediately after the env-scrub — `VCT_DISABLE_HOOKS=1 claude` disables every hook for debugging or CI. See [[Hook Discipline — VCT_DISABLE_HOOKS Escape Hatch]].
3. **Cross-OS portability** — `${TMPDIR:-${XDG_RUNTIME_DIR:-/tmp}}` instead of hardcoded `/tmp`. See [[Cross-OS Hook Portability]].
4. **`bash -n` syntax check** runs in CI on every commit touching `templates/hooks/`.

## Integration Points

- All hooks share `.claude/logs/` for output.
- Security hooks share credential patterns with `bash_security.py`.
- KG sync hooks all route through `sync_knowledge_graph.py`.
- Session metrics (compactions, failures) land under `~/.claude/metrics/`; gateway token accounting is separate, under the VCT state dir.

## Technical Details

- Hook scripts are bash by default; Python helpers run via the MCP venv.
- Hooks inherit the Claude Code process environment, with sensitive vars scrubbed by the env-scrub header.
- Blocking hooks should complete in <2s to avoid delaying Claude responses.
- Matchers use glob patterns; `*` matches all tools; `Edit(*)|Write(*)` matches file ops.
