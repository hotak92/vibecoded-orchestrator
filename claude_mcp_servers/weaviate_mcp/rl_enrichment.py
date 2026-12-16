# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""RL reranking + RL-telemetry-enrichment layer for the Weaviate MCP server.

v0.2.73 M-1: extracted VERBATIM from ``server.py`` (these 37 functions were
previously inline in the ~10k-line monolith). Behaviour is unchanged — this
is a pure move refactor. The ONLY textual changes to the bodies are
mechanical, behaviour-preserving qualifications:

  * References to server-module-level config constants / mutable caches
    (``ACTIVE_EMBEDDING``, ``EMBEDDING_MODEL``, ``logger``,
    ``_rl_client_instances``, ``_rl_telemetry_writers``,
    ``_rl_node_content_cache``, the ``_RL_*`` thresholds,
    ``_SERVER_INFERRED_BASE`` …) are now read/written through the ``server``
    module object. Those globals STAY in ``server.py`` because
    ``rl_client.search_pipeline`` and the test-suite already reach them via
    ``srv.<name>`` — moving them would fork the storage. Reading them via
    ``server.<name>`` at call time is value-identical (they are resolved
    once at server import and never rebound).
  * Cross-calls to server-side helpers (``get_weaviate_client``,
    ``_try_resolve_project_config``) and to SIBLING RL helpers
    (``_cosine``, ``_get_rl_telemetry_writer_for`` …) go through
    ``server.<fn>`` so the existing tests — which
    ``monkeypatch.setattr(srv, "_get_rl_telemetry_writer_for", …)`` /
    ``patch("…server._get_rl_client")`` and expect internal calls to observe
    the patch — keep working. ``server`` re-exports every function below into
    its own namespace, so ``server.<fn>`` is always a valid, patchable
    attribute.
  * One module-introspection idiom (``"ACTIVE_EMBEDDING" in globals()``) is
    rewritten to ``hasattr(server, "ACTIVE_EMBEDDING")`` so the guard checks
    the SERVER module's namespace (where the constant lives) rather than this
    module's.

Import-order: this module is only ever imported by ``server`` itself, at the
END of server's own body (the re-export block near the bottom of server.py).
By that point ``server`` is far enough initialised that the module-level
``from . import server`` below binds the real (in-``sys.modules``) module
object, and the 29 functions here that read ``server.<name>`` resolve it as a
normal module global. Nothing in this module touches ``server`` at its OWN
import time (only inside function bodies), so the circular edge never fires on
the real load path. Do NOT reorder: importing this module BEFORE ``server``
(which no shipped entrypoint, test, or script does — every caller imports
``weaviate_mcp.server``) would run server's re-export against a
half-initialised ``rl_enrichment``.

The sibling ``claude_mcp_servers.rl_client`` package (``search_pipeline.py``,
``citation_compute.py``, ``embed_regen.py``) reaches into ``server`` the same
way, but via CALL-TIME imports because those modules can be imported
standalone; this module cannot (server is its sole importer), so the
module-level binding is both sufficient and cheaper than 29 in-function imports.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import os
from pathlib import Path
from typing import Optional

# W3 (v0.2.92 wiring audit): the truncation property NAMES are defined ONCE
# in the writer-side home (``vco_lib.kg_truncation_tags``) and re-exported
# here so every reader AND every writer shares one definition. Import is
# module-level and loud — vco_lib is part of every healthy install (a failed
# import means a broken install, never a fallback case).
from vco_lib.kg_truncation_tags import (  # noqa: E402
    MEASURED_SLOTS_PROP,
    SECONDARY_TRUNCATED_SLOTS_PROP,
    TRUNCATED_SLOTS_PROP,
)

# The 29 functions below read server-module state as ``server.<name>`` (a
# module global). Rather than an EAGER ``from . import server`` — which binds
# ONE specific server module object at import time and desyncs if ``server`` is
# later re-imported while this module isn't (a partial ``sys.modules`` purge
# leaves the re-exported functions pointing at a STALE server, so a
# ``monkeypatch.setattr(new_server, …)`` isn't seen) — ``server`` is a LAZY
# PROXY that forwards every attribute access to the LIVE sibling ``server``
# module. This is:
#   * import-order-safe: nothing touches ``server`` at THIS module's load time
#     (the proxy resolves lazily on first attribute access, after both modules
#     have finished importing), so the circular edge never fires;
#   * re-import-safe: bare ``server.<name>`` always hits the CURRENT server
#     module, so a test that purges + re-imports the package (and patches the
#     fresh server) is observed correctly even by re-exported functions;
#   * dual-import-path-safe: this package can be loaded under TWO sys.modules
#     keys (``weaviate_mcp`` on the MCP path, ``claude_mcp_servers.weaviate_mcp``
#     on the repo-root test path), which are DISTINCT module objects. The proxy
#     resolves the sibling ``server`` under THIS module's OWN ``__package__``
#     (falling back to the other key), so ``patch.object(srv, …)`` on whichever
#     path the caller imported is the one the moved functions observe.
import sys as _sys
import types as _types

from . import kg_host as _kg_host  # noqa: E402 — stdlib-only resolver, no server import

# Sibling ``server`` module name(s) to resolve, current package first. Two keys
# exist when the package is imported under both path prefixes; prefer the one
# matching THIS module's __package__ so a patch on the caller's server object
# is seen.
_SERVER_MOD_NAMES = tuple(dict.fromkeys(  # de-dup, order-preserving
    n for n in (
        (f"{__package__}.server" if __package__ else None),
        "weaviate_mcp.server",
        "claude_mcp_servers.weaviate_mcp.server",
    ) if n
))


class _LazyServerProxy(_types.ModuleType):
    """Attribute access forwards to the live sibling ``server`` module."""

    def __init__(self) -> None:
        super().__init__(f"{__package__}._server_proxy" if __package__
                         else "weaviate_mcp._server_proxy")

    def _live(self):
        # BARE-SCRIPT case (the launcher runs ``python .../weaviate_mcp/server.py``,
        # so the RUNNING server is ``__main__`` — NOT ``weaviate_mcp.server``).
        # When ``__main__`` is that server, resolve IT: importing
        # ``weaviate_mcp.server`` would build a SECOND, fresh server object with
        # uninitialised state, desyncing the re-exported functions from the one
        # actually serving requests. Identify it STRICTLY by ``__file__`` ending
        # in ``weaviate_mcp/server.py`` — NOT by a mere ``hasattr`` sentinel:
        # under a shared test runner ``__main__`` is pytest, and a loose
        # attribute check would resolve the pytest process for every subsequent
        # test once anything set that attr on it (an ordering-pollution trap).
        # (The strict check lives in ONE home, ``kg_host._bare_script_server``,
        # shared with the light-host resolver.)
        _main = _kg_host._bare_script_server()
        if _main is not None and _main is not self:
            return _main
        for _name in _SERVER_MOD_NAMES:
            mod = _sys.modules.get(_name)
            if mod is not None and mod is not self:
                return mod
        # No server module under any known key. v0.2.102 W6-M: that is the hook
        # KG producer's process — answer with the LIGHT host
        # (``kg_query_core``), which serves the KG/RL state itself and imports
        # the server only for a name it does not carry. Pre-W6-M this imported
        # ``server`` here (~0.7 s per hook run).
        return _kg_host.host(__package__)

    def __getattr__(self, name):
        return getattr(self._live(), name)


server = _LazyServerProxy()  # noqa: F811 — module-level attr source for server.<name>

# Answer-window matcher: single source of truth lives in
# ``rl_client.answer_window`` (imported here the same way server.py did — one
# concern, one home; the monitor + Stop-hook drain must agree byte-for-byte).
from claude_mcp_servers.rl_client.answer_window import (  # noqa: E402 — kept beside the comment above, mirroring server.py's late import
    match_position_for_query as _match_position_for_query,
)

def _rl_load_messages(transcript_path: "Path") -> list[dict]:
    """Load all JSONL messages from a transcript file.

    v0.2.70 (S2): thin shim to the shared ``rl_client.answer_window`` loader —
    one home shared by the MCP monitor AND the Stop-hook drain.

    v0.2.73 (Concern-B): routes through ``load_messages_cached`` so a poll that
    re-loads an UNCHANGED transcript (identical mtime+size) returns the already-
    parsed messages without re-reading or re-JSON-parsing a single byte. The
    monitor polls every ``_RL_MONITOR_POLL_INTERVAL`` and, pre-Concern-B, this
    re-parsed the whole (growing) transcript on EVERY poll — O(file × polls).
    W6-MEM: a GROWN transcript costs only its appended bytes (incremental
    parse), the messages are slimmed to the fields the answer-window consumers
    read, and the monitor calls this from a worker thread
    (``_rl_scan_candidate`` via ``_rl_scan_off_loop``). The extracted answer
    window is unchanged; the drain uses the same shared loader
    (mirror-don't-fork).
    """
    from claude_mcp_servers.rl_client.answer_window import load_messages_cached
    return load_messages_cached(transcript_path)

def _rl_find_kg_positions(messages: list[dict]) -> list[tuple[int, int]]:
    """Return (msg_idx, blk_idx) for every KG search tool_use block.

    v0.2.70 (S2): thin shim to ``rl_client.answer_window.find_kg_positions``.
    """
    from claude_mcp_servers.rl_client.answer_window import find_kg_positions
    return find_kg_positions(messages)

def _rl_extract_answer_window(
    messages: list[dict],
    start_msg_idx: int,
    start_blk_idx: int,
) -> tuple[str, bool]:
    """
    Extract text produced by Claude after the KG search at (start_msg_idx, start_blk_idx).

    V52-N rewrite (2026-06-09): the extractor is now TOOL-AGNOSTIC and does
    NOT stop on a human turn. User direction verbatim:

      * "make it agnostic from used tool, just log the 'input' of the tool
        use, and discard its 'output'"
      * "if tool name ends up in the output it's ok"
      * "human input should not interrupt 'accumulation'"

    Concretely, this function scans every assistant message from
    ``start_msg_idx`` to the end of the transcript and accumulates:

      * All ``text`` blocks.
      * All ``thinking`` blocks (Claude's internal scratch -- useful RL
        signal).
      * For EVERY ``tool_use`` block (regardless of tool name): the tool
        name + a JSON dump of the ``input`` field. ``toolUseResult`` /
        tool-output blocks are explicitly EXCLUDED -- they would dominate
        the answer window with shell output, file dumps, and API JSON,
        drowning out the citation signal.

    Stop conditions (whichever comes first):
      * Token-equivalent accumulation reaches
        ``_RL_MONITOR_ANSWER_THRESHOLD_TOKENS`` (~4x chars). Returns
        ``complete=True`` and a truncated window.
      * End of transcript. Returns ``complete=False`` -- the monitor keeps
        polling.

    Crucially, human turns are NO LONGER a stop condition. Subsequent
    assistant blocks count as part of the SAME answer accumulation; this
    captures the realistic case where the user types a quick follow-up
    ("yes, continue") and Claude resumes producing citation-bearing text.
    The legacy human-turn stop caused the accumulator to fire on a tiny
    sub-25k-token slice and then the citation gate rejected it as too
    short -- silent drop.

    Per-tool-use input is truncated to ``_RL_TOOL_CONTENT_LIMIT`` chars
    to bound any single tool call's contribution; the max-over-chunks
    cosine downstream means the relevant chunk still dominates.

    Returns (text, complete).

    v0.2.70: the extraction logic now lives in the shared module
    ``claude_mcp_servers.rl_client.answer_window`` so the in-MCP monitor AND
    the Stop-hook drain (``scripts/rl_drain_citations.py``) use ONE home
    (modularity ruling). This is a thin shim that forwards the MCP's tunable
    thresholds; the body is byte-equivalent to the pre-extraction V52-N code.
    """
    from claude_mcp_servers.rl_client.answer_window import extract_answer_window
    return extract_answer_window(
        messages,
        start_msg_idx,
        start_blk_idx,
        threshold_tokens=server._RL_MONITOR_ANSWER_THRESHOLD_TOKENS,
        tool_content_limit=server._RL_TOOL_CONTENT_LIMIT,
    )

async def _resolve_claude_session_dir(workspace_path: Path) -> "Path | None":
    """Resolve the Claude session-transcript directory for a workspace.

    Source of truth: ``vct-hub`` (per the launcher-as-router pattern —
    the hub knows ``projects.folder_path`` for every registered project
    and computes the slug once at registration time using the canonical
    ``vco_lib.project_config.claude_session_dir_for`` helper). Falls
    back to a local slug heuristic when the hub is unreachable so MCPs
    still function during:

    * Hub-startup races (MCP subprocess imports before ``session-start-
      ensure-hub.sh`` finishes spinning up vct-hub).
    * Free-tier installs that don't run the launcher GUI at all.
    * The brief window after a launcher restart when the in-process 5 s
      discovery cache has expired but the new token hasn't been read.

    The fallback path implements the FULL Claude Code slug rule (``/`` +
    ``_`` + ``.`` → ``-``) rather than the half-rule that was inlined
    here in v0.2.30 and earlier. That half-rule caused the 97.7%
    orphan-citation rate documented in the v0.2.31 bug report
    (``.claude/context/plans/rl-citation-monitor-bug-report-2026-05-23.md``)
    for any workspace whose absolute path contained underscores.

    Returns the resolved :class:`Path` (which may or may not exist on
    disk — caller checks ``.exists()``), or ``None`` if the resolved
    candidate doesn't exist on disk (fresh workspace that hasn't been
    opened in Claude Code yet → no session-jsonl dir → nothing to
    poll). The ``None`` sentinel is preserved from the pre-v0.2.31
    implementation so the calling code path stays the same.
    """
    # Primary path: ask vct-hub. Reuses the cached resolver result
    # populated at module import time (`_try_resolve_project_config`)
    # so we don't issue a fresh HTTP call on every poll iteration.
    cfg = server._try_resolve_project_config()
    if cfg is not None:
        # ProjectConfig has `claude_session_dir` from v0.2.31 onward;
        # older hubs paired with new MCPs omit the field, in which case
        # getattr returns "" and we fall through to the local rule.
        # The empty-string check is defensive — the field is required
        # in the v0.2.31+ contract, but a pre-v0.2.31 hub paired with
        # a v0.2.31 MCP would emit a body without it and the resolver
        # would error out at the dataclass level. The fallback covers
        # that mismatch.
        candidate_str = getattr(cfg, "claude_session_dir", "") or ""
        if candidate_str:
            candidate = Path(candidate_str)
            return candidate if candidate.exists() else None

    # Fallback: replicate Claude Code's slug rule locally. Mirrors the
    # canonical helper in vco_lib.project_config.claude_session_dir_for
    # (`/` + `_` + `.` → `-`). Inlined here rather than imported so
    # this MCP keeps working even when vco_lib fails to import (the
    # `_HAS_PROJECT_CONFIG=False` branch above).
    slug = str(workspace_path).replace("/", "-").replace("_", "-").replace(".", "-")
    candidate = Path.home() / ".claude" / "projects" / slug
    return candidate if candidate.exists() else None

def _rl_find_all_transcripts_in_dir(slug_dir: Path) -> "list[Path]":
    """Return all .jsonl transcripts in a given slug dir, newest first.

    Split out of :func:`_rl_find_all_transcripts` for testability —
    the dir-resolution path is async (hub-aware), but the actual
    file-glob is pure I/O and benefits from being a separate sync
    helper.

    v0.2.47 RL-7.5 (2026-06-04): also includes subagent transcripts at
    ``<slug>/<parentSessionId>/subagents/agent-<agentId>.jsonl`` so the
    monitor finds KG searches performed BY subagents. Subagent transcripts
    have the same ``{type, message: {content: [blocks]}}`` shape as parent
    transcripts (verified via Claude Code docs + filesystem probe
    2026-06-04), so ``_rl_extract_answer_window`` works unchanged. Each
    subagent file is independent — the seq-based tiebreak inside
    ``_rl_answer_monitor`` still matches a KG call to its rightful
    transcript because each subagent only sees its own KG search history.
    """
    if not slug_dir.exists():
        return []
    parent_transcripts = list(slug_dir.glob("*.jsonl"))
    # Subagent transcripts live under each parent session's subdirectory.
    # We don't need to filter by parent session — every subagent file is
    # a potential candidate for the KG-call lookup.
    subagent_transcripts = list(slug_dir.glob("*/subagents/agent-*.jsonl"))
    all_transcripts = parent_transcripts + subagent_transcripts
    return sorted(
        all_transcripts,
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

async def _rl_find_all_transcripts() -> "list[Path]":
    """Return all .jsonl transcripts in the project slug dir, newest first.

    v0.2.31: resolves the slug dir via :func:`_resolve_claude_session_dir`
    (hub-primary, local-slug fallback with the COMPLETE rule). Replaces
    the broken inline ``str(_SERVER_INFERRED_BASE).replace("/", "-")``
    that only handled the path-separator substitution and missed the
    underscore rule.
    """
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.exists():
        return []
    slug_dir = await server._resolve_claude_session_dir(server._SERVER_INFERRED_BASE)
    if slug_dir is None:
        return []
    return server._rl_find_all_transcripts_in_dir(slug_dir)

def _rl_is_literal_cited(node: dict, answer_text_lower: str) -> bool:
    """v0.2.47 RL-7: True iff any identity-form of `node` appears in the answer.

    The forms checked (in order):
      1. ``[[Title]]`` exact-match wikilink (Obsidian style).
      2. ``[[Title]]`` lower-cased exact-match (case-insensitive markdown).
      3. ``\\bTitle\\b`` word-boundary regex against the lower-cased answer.
      4. Same three forms for the file_path slug (the stem, e.g.
         ``foo`` from ``knowledge/concepts/foo.md``).
      5. Same for the full file_path (with and without the ``.md`` suffix).

    Caller passes a pre-lowered ``answer_text_lower`` — the helper is called
    in a tight per-node loop and re-lowering each time would waste cycles.

    Skips titles shorter than ``_RL_LITERAL_CITED_MIN_TITLE_LEN`` (default 3)
    to avoid the "RL" / "AI" / "url" / "curl" false-positive class. Same
    rule as ``claude_mcp_servers/rl_reranker/retrieval_rl.py``.
    """
    if not isinstance(node, dict):
        return False

    forms: list[str] = []
    title = (node.get("title") or "").strip()
    if title and len(title) >= server._RL_LITERAL_CITED_MIN_TITLE_LEN:
        forms.append(title)
    file_path = (node.get("file_path") or "").strip()
    if file_path:
        from pathlib import Path as _Path
        slug = _Path(file_path).stem
        if slug and len(slug) >= server._RL_LITERAL_CITED_MIN_TITLE_LEN:
            forms.append(slug)
        forms.append(file_path)
        if file_path.endswith(".md"):
            forms.append(file_path[:-3])

    if not forms:
        return False

    import re as _re
    for form in forms:
        form_lower = form.lower()
        # WikiLink form: `[[Title]]` exact match (case-insensitive).
        if f"[[{form_lower}]]" in answer_text_lower:
            return True
        # Word-boundary match for the bare form.
        try:
            if _re.search(r'\b' + _re.escape(form_lower) + r'\b', answer_text_lower):
                return True
        except _re.error:
            # Malformed regex — defensively skip; never crash the monitor.
            continue
    return False

async def _rl_compute_and_write_citations(
    task_id: str,
    answer: str,
    ctx: dict,
) -> "dict | None":
    """v0.2.47 RL-7: compute the citation event from a complete answer + write it.

    Reads the per-task cache populated by ``_rl_cache_and_rerank`` (the node
    list with `n_emb` + metadata, the query embedding, the active embedding
    model). Chunks the answer via ``Chunker.for_model(active_model)``,
    embeds each chunk via the cached ``EmbeddingService``, then for each
    node:

      - ``cosine_sims[title] = max(_cosine(answer_chunk_emb, node.n_emb))``
        across all answer chunks. Skips nodes without ``n_emb``.
      - ``literal_cited[title]`` via ``_rl_is_literal_cited(node, answer_lower)``.

    Calls ``compute_unified_targets(cosine_sims, literal_cited, None)`` to
    derive the binary ``cited`` map (target > 0.6), then writes the citation
    event via ``RLTelemetryWriter.log_citations`` — which POSTs to the
    launcher's hub per C6c.

    v0.2.47 RL-7/8 (C8): the function now ALSO mutates ``ctx`` in place,
    adding ``cosine_sims_computed`` and ``literal_cited_computed`` keys.
    The caller (``_rl_answer_monitor``) reads these to build the container
    POST payload without re-embedding. Returns the result dict on success
    (containing ``cosine_sims`` and ``literal_cited``) or ``None`` on
    soft-fail. Soft-fail throughout: missing cache / no embedding service
    / chunker error / hub POST 5xx all return ``None`` and log at debug.

    The caller decides whether to also POST to the RL container's
    ``/rl_update`` after this returns; the two writes are independent
    (citation logging is unconditional; container training is gated on the
    RL container running and online training being enabled).

    v0.2.70: the compute core now lives in the shared module
    ``claude_mcp_servers.rl_client.citation_compute`` so the in-MCP monitor AND
    the Stop-hook drain (``scripts/rl_drain_citations.py``) use ONE home
    (modularity ruling). This is a thin shim; the body is behaviour-equivalent
    to the pre-extraction code (it mutates ``ctx`` in place with
    ``cosine_sims_computed`` / ``literal_cited_computed`` and returns the same
    ``{cosine_sims, literal_cited, cited}`` dict).
    """
    from claude_mcp_servers.rl_client.citation_compute import compute_citation
    return compute_citation(task_id, answer, ctx, write=True)

def _rl_force_flush_sentinel_path() -> "Path":
    """Resolve the V52-N compaction sentinel path relative to the project root.

    Path is ``<root>/.claude/state/rl_monitors_force_flush.flag``, the root
    being :func:`vco_lib.project_root.resolve_project_root` —
    ``CLAUDE_PROJECT_DIR``, else the nearest VCO project above the MCP's cwd —
    and, only when neither names a project, ``_SERVER_INFERRED_BASE`` (the
    install this module runs from; correct for the orchestrator root itself).
    Pre-v0.2.102 the cwd rung was missing, so a non-root project whose MCP
    lacked ``CLAUDE_PROJECT_DIR`` polled the ORCHESTRATOR's flag. The
    sentinel is created by ``templates/hooks/pre-compact-save.{sh,ps1}``
    (always handed ``CLAUDE_PROJECT_DIR`` by the harness) immediately before
    Claude Code compacts the context; this monitor polls for it on every
    iteration and, when present, fires with whatever it has accumulated
    so far. This is a read + unlink of an existing flag, never a write that
    could plant a stray ``.claude/``, so the install-root last resort stays.
    """
    from vco_lib.project_root import resolve_project_root

    root = resolve_project_root()
    if root is not None:
        return root / server._RL_MONITOR_FORCE_FLUSH_SENTINEL
    return server._SERVER_INFERRED_BASE / server._RL_MONITOR_FORCE_FLUSH_SENTINEL

def _rl_check_force_flush() -> bool:
    """Return True iff the V52-N compaction-sentinel file exists.

    Soft-fail: any filesystem error returns False so the monitor keeps
    polling normally rather than crashing on a transient ENOENT race.
    """
    try:
        return server._rl_force_flush_sentinel_path().exists()
    except Exception:
        return False

def _rl_clear_force_flush() -> None:
    """Delete the V52-N sentinel after a fire so subsequent compactions can re-arm.

    Soft-fail: missing file / permission error / race with the hook all
    return silently. Worst case a future poll sees a stale sentinel and
    fires once on an already-emitted task -- the per-task cache is popped
    so the second fire is a no-op.
    """
    try:
        path = server._rl_force_flush_sentinel_path()
        if path.exists():
            path.unlink()
    except Exception:
        pass

def _rl_human_turn_after(messages: list[dict], start_msg_idx: int) -> bool:
    """F-B: True iff a human (user) turn appears after the KG search position.

    The natural end of "this answer" is the first user turn following the
    search tool_use. Used as the EARLIER-fire trigger so the monitor fires
    promptly instead of polling for up to 60 min. Tool-result messages are
    also ``type == "user"`` in the transcript, so we require a user message
    that carries a plain ``text`` (or string) content block — a real human
    turn, not a tool_result envelope.
    """
    for msg_idx in range(start_msg_idx + 1, len(messages)):
        msg = messages[msg_idx]
        if msg.get("type") != "user":
            continue
        content = msg.get("message", {}).get("content", [])
        if isinstance(content, str) and content.strip():
            return True
        if isinstance(content, list):
            for block in content:
                if isinstance(block, str) and block.strip():
                    return True
                if isinstance(block, dict) and block.get("type") == "text":
                    if (block.get("text") or "").strip():
                        return True
    return False

def _rl_claim_own_pending_file(
    task_id: str, staged_path: "str | None",
) -> "tuple[str, Path | None, Path | None]":
    """F-QUEUE / v0.2.102 W6-FIN: claim THIS retrieval's pending file before
    the monitor computes its citation.

    The MCP path stages a pending file (the drain's backstop) AND keeps the
    ctx in memory, so a Stop-hook drain that runs while the monitor computes
    used to score the same citation a second time. The monitor now takes the
    drains' own claim (``citation_pending.claim_task_pending`` — one claim
    rule for all three consumers) and computes only while it holds it, or
    when nothing was ever staged. Returns ``(state, claimed, pending_path)``
    as documented there; on a soft failure of the lookup itself the state is
    ``"unstaged"`` only when no path was staged, else ``"taken"`` — never a
    second write.
    """
    try:
        from claude_mcp_servers.rl_client.citation_pending import claim_task_pending

        return claim_task_pending(task_id, staged_path=staged_path)
    except Exception as exc:  # noqa: BLE001
        server.logger.info("RL monitor %s: pending-file claim failed (%s)", task_id[:8], exc)
        return ("taken", None, None) if staged_path else ("unstaged", None, None)


def _rl_release_own_pending_file(
    task_id: str, claimed: "Path | None", pending_path: "Path | None", landed: bool,
) -> None:
    """Leave path of a claim taken by :func:`_rl_claim_own_pending_file`: a
    landed write consumes the file through the one finish rule every scorer
    shares (``citation_pending.finish_scored``, which also consumes a
    re-stage of the task that landed during the compute — review R7-1);
    EVERY other outcome (no result, an error, a cancellation) renames it
    back so the Stop-hook drain scores it. No-op without a claim. Never
    raises."""
    if claimed is None:
        return
    try:
        from claude_mcp_servers.rl_client.citation_pending import (
            delete_pending,
            finish_scored,
            release_claim,
        )

        if landed:
            if pending_path is not None:
                finish_scored(claimed, pending_path)
            else:
                delete_pending(claimed)
        elif pending_path is not None:
            release_claim(claimed, pending_path)
    except Exception as exc:  # noqa: BLE001 — a stuck claim is re-adopted by the next drain
        server.logger.info(
            "RL monitor %s: could not hand the pending file back (%s); "
            "the next Stop-hook drain re-adopts it", task_id[:8], exc,
        )

def _rl_scan_candidate(
    candidate: "Path", query_snippet: str, pos_idx: int,
) -> "tuple[str, bool, bool] | None":
    """Load one candidate transcript and locate this retrieval's answer window.

    The synchronous half of one monitor poll, run on the dedicated scan
    executor (``_rl_scan_off_loop``) so neither the transcript parse nor the
    O(messages) scans block the event loop (W6-MEM). Returns None when the query is not found in this transcript, else
    ``(answer, complete, human_turn)`` — ``human_turn`` is whether a human turn
    follows the search, evaluated only when it can matter (an incomplete,
    non-empty window), exactly as the inline code it replaces did.
    """
    messages = server._rl_load_messages(candidate)
    kg_positions = server._rl_find_kg_positions(messages)

    # Find matching position by query fingerprint + seq tiebreak.
    # v0.2.70 (S2): the matcher lives in rl_client.answer_window so the
    # MCP monitor and the Stop-hook drain agree byte-for-byte on which
    # answer window belongs to which retrieval (one home).
    matched_pos = _match_position_for_query(
        messages, kg_positions, query_snippet, pos_idx
    )
    if matched_pos is None:
        return None

    start_msg_idx, start_blk_idx = matched_pos
    # Right transcript — check if answer is complete
    answer, complete = server._rl_extract_answer_window(messages, start_msg_idx, start_blk_idx)
    human_turn = False
    if not complete and answer.strip():
        human_turn = bool(server._rl_human_turn_after(messages, start_msg_idx))
    return answer, complete, human_turn

# W6-MEM R3: the monitor's transcript scans run on their OWN small executor,
# never on the loop's default executor. A first parse of a GB-scale transcript
# takes seconds; on the default executor (min(32, cpu+4) workers) dozens of
# live monitors could fill it, and every ``asyncio.to_thread`` call in the
# server (query embeddings for hybrid_search, ``embeddings.py``) would queue
# behind them. Two workers: scans of two different transcripts proceed side by
# side, and monitors beyond that wait for a scan slot instead of a tool call
# waiting for them. Created lazily; its threads are ordinary (non-daemon)
# executor workers, so a scan in progress is always allowed to finish — nothing
# here cancels or abandons work.
_RL_SCAN_WORKERS = 2
_rl_scan_pool: "concurrent.futures.ThreadPoolExecutor | None" = None
# path(str) -> [asyncio.Lock, users]. Monitors on the SAME transcript take
# turns in the event loop (free) rather than each occupying a scan worker that
# would then block on the transcript's cache lock; the last user removes the
# entry. Touched only from the event-loop thread, so no thread lock is needed.
_rl_scan_gates: "dict[str, list]" = {}


def _rl_get_scan_pool() -> "concurrent.futures.ThreadPoolExecutor":
    global _rl_scan_pool
    if _rl_scan_pool is None:
        _rl_scan_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=_RL_SCAN_WORKERS, thread_name_prefix="vco-rl-scan",
        )
    return _rl_scan_pool


async def _rl_scan_off_loop(
    candidate: "Path", query_snippet: str, pos_idx: int,
) -> "tuple[str, bool, bool] | None":
    """Run ``_rl_scan_candidate`` on the dedicated scan executor, one scan per
    transcript at a time (see ``_rl_scan_pool`` / ``_rl_scan_gates``)."""
    key = str(candidate)
    slot = _rl_scan_gates.get(key)
    if slot is None:
        slot = _rl_scan_gates[key] = [asyncio.Lock(), 0]
    slot[1] += 1
    try:
        async with slot[0]:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                _rl_get_scan_pool(),
                functools.partial(_rl_scan_candidate, candidate, query_snippet, pos_idx),
            )
    finally:
        slot[1] -= 1
        if slot[1] <= 0 and _rl_scan_gates.get(key) is slot:
            del _rl_scan_gates[key]

async def _rl_answer_monitor(task_id: str, seq: int, query: str) -> None:
    """
    Background asyncio task: poll the session transcript until Claude's answer
    after the KG search is available, then POST to rl_server /rl_update.

    V52-N stop conditions (whichever comes first):
      - Answer window accumulates >= ``_RL_MONITOR_ANSWER_THRESHOLD_TOKENS``
        (25 000 tokens, matching the citation gate).
      - The PreCompact hook drops ``.claude/state/rl_monitors_force_flush.flag``
        -- the monitor fires with whatever's accumulated so far (could be
        less than the threshold) and deletes the sentinel so subsequent
        compactions re-arm.
      - Hard timeout ``_RL_MONITOR_TIMEOUT`` seconds (60 min safety valve,
        raised from 10 min pre-V52-N). This is the MONITOR's own lifetime,
        not a scoring deadline (v0.2.102 W6-RL2): a monitor that gives up
        has taken no claim, so the staged pending file stays for the
        Stop / SessionEnd drains, which score it when its chat ends.

    v0.2.70 (F-B): two lifecycle fixes:
      1. ``ctx`` is captured into THIS task's closure (``held_ctx``) on the
         first poll where it is available in ``_rl_node_content_cache`` — so a
         LATE fire no longer depends on the 256-entry process-global LRU still
         holding ``task_id``. Pre-F-B the monitor popped the cache at fire time;
         by then later traffic had evicted it (the cache aggregates across all
         transcripts a single long-lived MCP subprocess serves), yielding
         ``ctx=None`` and a silent skip. Holding it in the closure removes the
         global-state coupling entirely.
      2. An EARLIER fire is restored: once a NEW human turn appears after the
         search (the natural end of THAT answer) AND the gate is met, the
         monitor fires immediately rather than waiting up to 60 min — so it
         fires well before eviction would ever have been a risk, even for the
         closure-held ctx. (Accumulation across human turns is preserved for
         the durable pending-queue path; this in-process trigger is the belt to
         the queue's suspenders.)

    The `seq` value is the 1-based call counter for this MCP process; it maps to
    the (seq-1)'th KG search position in the transcript (0-based rank).

    Works across parallel chats: scans all transcripts in the project slug dir and
    picks the one that contains this query at the expected seq position, preventing
    cross-contamination between simultaneously open VS Code windows.
    """
    from pathlib import Path as _Path

    deadline = asyncio.get_event_loop().time() + server._RL_MONITOR_TIMEOUT
    pos_idx = seq - 1  # 0-based index into kg_positions list
    query_snippet = query[:120]  # used to verify we're reading the right transcript

    # F-B: hold the staged ctx in THIS task's closure so a late fire never
    # depends on the LRU still holding task_id. Captured lazily on the first
    # poll it's available (the populate runs just after the spawn).
    held_ctx: "dict | None" = None

    # v0.2.73 (Concern-B): per-task idle-poll short-circuit cache. Maps every
    # candidate transcript path → its last-seen (mtime, size) signature. When a
    # poll finds NO candidate has changed since the previous poll (and no
    # force-flush), there is provably no new assistant output to re-read,
    # re-parse, or recount — so we skip the entire scan+load+extract for that
    # poll. This removes the bulk of the O(file_size × poll_count) re-read waste
    # (most polls on a long session are idle). It is monitor-local state (the
    # one-shot drain never polls), so it lives here, not in the shared loader.
    _last_stat_sig: "dict[str, tuple[float, int] | None]" = {}
    from claude_mcp_servers.rl_client.answer_window import stat_signature as _stat_sig

    # Phase 1 + 2 combined: find the right transcript and poll for completion
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(server._RL_MONITOR_POLL_INTERVAL)

        # F-B: snapshot the ctx into the closure as soon as it's available.
        # We do NOT pop here — the populate path manages the cache size; we
        # only need a private reference that eviction can't strand. W6-MEM:
        # the reference held is the COMPACT entry (expanded only at fire), so
        # a monitor polling for up to an hour pins ~1/8 of the old bytes.
        if held_ctx is None:
            _staged = server._rl_node_content_cache.get(task_id)
            if _staged is not None:
                held_ctx = _staged

        # V52-N: check the compaction sentinel BEFORE scanning transcripts.
        # When set, we force-fire on whatever's accumulated regardless of
        # the natural threshold. Clearing happens after the fire below so
        # subsequent compactions re-arm cleanly.
        force_flush = server._rl_check_force_flush()

        # Scan all transcripts for the one that contains our query at pos_idx
        candidates = await server._rl_find_all_transcripts()
        # Also try CLAUDE_SESSION_ID fallback (CLI mode)
        if not candidates:
            session_id = os.getenv("CLAUDE_SESSION_ID", "")
            if session_id:
                projects_dir = _Path.home() / ".claude" / "projects"
                for f in sorted(projects_dir.rglob(f"{session_id}.jsonl")):
                    candidates = [f]
                    break

        # Concern-B idle short-circuit: recompute each candidate's (mtime, size)
        # signature and compare to the previous poll. Skip the scan iff the set
        # of candidates is unchanged AND every candidate's signature is unchanged
        # AND we are not force-flushing. A new/removed candidate or any changed
        # signature (new bytes appended) forces a full scan this poll. On error
        # stat_signature returns None → treated as "changed" (never skip on a
        # stat hiccup — correctness over the micro-optimisation).
        if candidates and not force_flush:
            _cur_sig = {str(c): _stat_sig(c) for c in candidates}
            _unchanged = (
                bool(_last_stat_sig)
                and set(_cur_sig) == set(_last_stat_sig)
                and all(
                    v is not None and _last_stat_sig.get(k) == v
                    for k, v in _cur_sig.items()
                )
            )
            _last_stat_sig = _cur_sig
            if _unchanged:
                continue
        elif candidates:
            # force_flush poll — refresh the cache so the NEXT idle poll compares
            # against current state, but do not skip (we must fire now).
            _last_stat_sig = {str(c): _stat_sig(c) for c in candidates}

        for candidate in candidates:
            # W6-MEM: the transcript load (a parse of every new byte) and the
            # O(messages) scans run in a worker thread — on a GB-scale
            # transcript they take seconds, and inside the event loop they
            # stalled every concurrent MCP tool call for that long. R3: on the
            # dedicated scan executor, so they never fill the default one.
            scanned = await _rl_scan_off_loop(candidate, query_snippet, pos_idx)
            if scanned is None:
                continue
            answer, complete, human_turn = scanned
            fire_reason = "threshold" if complete else ""
            # V52-N: the sentinel forces fire even when the extractor returned
            # complete=False (i.e. we haven't accumulated enough yet but compaction
            # is about to happen and we'd lose access to the transcript).
            if force_flush and answer.strip():
                complete = True
                fire_reason = "force_flush"
                server.logger.debug(
                    "RL monitor %s: force-flush sentinel detected; firing with %d chars accumulated",
                    task_id[:8], len(answer),
                )
            # F-B: earlier fire on a new human turn after the search. The
            # natural end of THIS answer is the first human turn following the
            # KG call; firing there (rather than waiting up to 60 min) makes the
            # monitor fire promptly. Gated on the same token floor as the
            # threshold path so we don't fire on a noisy preamble.
            if not complete and answer.strip():
                if human_turn:
                    try:
                        from claude_mcp_servers.weaviate_mcp.chunking import TokenCounter
                        _tok = TokenCounter.count_tokens(answer)
                    except Exception:
                        _tok = len(answer) // 4
                    if _tok >= server._RL_MIN_ANSWER_TOKENS_FOR_CITATION:
                        complete = True
                        fire_reason = "human_turn"
                        server.logger.debug(
                            "RL monitor %s: human-turn fire (%d tokens accumulated)",
                            task_id[:8], _tok,
                        )
            if complete and answer.strip():
                # v0.2.47 RL-7: MCP-side citation write (replaces the
                # pre-v0.2.47 container-coupled write path that silently
                # broke when the container was down — the failure mode
                # diagnosed in `mcp-rl-online-training-monitor.md`
                # §"Third silent failure mode"). Independent of the
                # container POST below: writes the citation event to
                # launcher.db via the hub regardless of whether the
                # container is running. Soft-fail: a False return
                # leaves the container leg unaffected.
                #
                # v0.2.47 RL-7.5: token-based gate (default 25k tokens via
                # RL_MIN_ANSWER_TOKENS_FOR_CITATION env). Protects against
                # cosine-noise from streaming snapshots — Claude often
                # emits a "Sure! Let me look that up..." prefix before
                # the substantive response, and using that early answer
                # would write a noisy event we'd never overwrite.
                # 25k tokens ≈ 2-3 chunks at qwen3's xlarge preset; enough
                # for max-over-chunks cosine to discriminate cited-vs-not.
                # Falls back to char-based approximation when TokenCounter
                # is unavailable (1 token ≈ 4 chars).
                try:
                    from claude_mcp_servers.weaviate_mcp.chunking import TokenCounter
                    answer_token_count = TokenCounter.count_tokens(answer)
                except Exception:
                    answer_token_count = len(answer) // 4

                # F-B: use the closure-held ctx (captured on an earlier poll)
                # so a late fire is not stranded by LRU eviction. Fall back to
                # the cache for the (rare) case the very first poll already had
                # a complete answer. We still pop the cache to free the slot.
                #
                # W6-MEM: the cache stores the ctx COMPACTED (vectors packed in
                # ``array`` buffers); ``expand_ctx`` hands every consumer below
                # — the citation compute, the ``ctx`` riders, the /rl_update
                # payload — a plain-list copy with the identical values. A ctx
                # that was never compacted (a plain-list entry) passes through.
                from claude_mcp_servers.rl_client.ctx_compact import expand_ctx
                ctx = expand_ctx(held_ctx or server._rl_node_content_cache.get(task_id))
                # W6-FIN: the staged pending path rides in the in-memory entry
                # only; take it out so no consumer below ever sees it.
                from claude_mcp_servers.rl_client.citation_pending import (
                    CTX_PENDING_PATH_KEY,
                )
                staged_path = ctx.pop(CTX_PENDING_PATH_KEY, None) if ctx is not None else None
                server._rl_node_content_cache.pop(task_id, None)
                # Keep the byte-bound size ledger (one home: rl_state) in step,
                # so the next store need not reconcile it against the cache.
                from claude_mcp_servers.weaviate_mcp import rl_state as _rl_state
                _rl_state._rl_node_content_cache_sizes.pop(task_id, None)
                # F-LOG: persist answer-window length + the fire reason so the
                # "≥25k tokens" distribution and monitor lifecycle are auditable
                # from stored data (pre-F-LOG both were un-observable).
                server.logger.info(
                    "RL monitor %s: fire reason=%s window_tokens=%d window_chars=%d",
                    task_id[:8], fire_reason, answer_token_count, len(answer),
                )
                citation_result: "dict | None" = None
                if answer_token_count >= server._RL_MIN_ANSWER_TOKENS_FOR_CITATION:
                    if ctx is not None:
                        # v0.2.73 RL-6: stamp fire_reason + window_tokens onto
                        # the ctx so the citation EVENT stores them (pre-RL-6
                        # they existed only in the logger.info line above).
                        ctx["fire_reason"] = fire_reason
                        ctx["window_tokens"] = answer_token_count
                        # v0.2.102 W6-FIN: CLAIM the pending file before the
                        # compute — the same rename-claim both Stop-hook drains
                        # take — so a drain running during this compute no
                        # longer sees the file (and a drain already holding it
                        # makes the monitor stand down). Pre-fix the monitor
                        # computed, wrote, and only then deleted the file: a
                        # drain in that window scored the citation twice.
                        claim_state, claimed, pending_path = (
                            server._rl_claim_own_pending_file(task_id, staged_path)
                        )
                        if claim_state == "taken":
                            server.logger.info(
                                "RL monitor %s: a Stop-hook drain holds or already "
                                "scored this citation; not computing it again",
                                task_id[:8],
                            )
                        else:
                            try:
                                citation_result = await server._rl_compute_and_write_citations(
                                    task_id, answer, ctx,
                                )
                            except Exception as exc:
                                server.logger.debug(
                                    "RL monitor %s: citation write raised (%s); continuing",
                                    task_id[:8], exc,
                                )
                            finally:
                                # F-QUEUE (W3R-1): only a LANDED write consumes
                                # the file; a failed/soft-failed write, an error
                                # or a cancellation hands the claim back so the
                                # drain retries it — never lost, never cancelled
                                # by us.
                                server._rl_release_own_pending_file(
                                    task_id, claimed, pending_path,
                                    landed=citation_result is not None,
                                )
                            if citation_result is None:
                                server.logger.info(
                                    "RL monitor %s: citation write did not land; "
                                    "pending file (if staged) left for the Stop-hook drain",
                                    task_id[:8],
                                )
                    else:
                        # F-B observability: ctx genuinely unavailable (never
                        # staged) — make the skip visible instead of silent.
                        # The pending file is KEPT (W3R-1), so the drain can
                        # still anchor the answer by timestamp (G5) — this
                        # "deferred to the drain" line is literally true.
                        server.logger.info(
                            "RL monitor %s: gate met but ctx unavailable; "
                            "citation deferred to Stop-hook drain",
                            task_id[:8],
                        )
                else:
                    # W3R-1: a sub-gate fire (force_flush on a short window)
                    # KEEPS the pending file: the Stop-hook drain re-anchors
                    # the answer by timestamp and applies its own floors
                    # (25k / terminal_floor / soft_terminal), so the retrieval
                    # is labeled at session end instead of never. INFO, not
                    # DEBUG — this used to be the silent-loss path.
                    server.logger.info(
                        "RL monitor %s: answer below citation gate (%d tokens < %d); "
                        "pending file left for the Stop-hook drain",
                        task_id[:8], answer_token_count, server._RL_MIN_ANSWER_TOKENS_FOR_CITATION,
                    )

                # v0.2.47 C8: container POST uses the pre-packed payload
                # shape. Only fires when (a) the container is reachable
                # (client.enabled), (b) we have the ctx + computed
                # cosine_sims/literal_cited (i.e. citation write ran),
                # AND (c) we have at least one trainable signal. Container
                # is pure-train: MCP supplies everything pre-frozen.
                #
                # No RL container wired: the citation event is already
                # recorded by the writer above; there is nothing to train,
                # so a silent skip here is correct.
                #
                # v0.2.73 Concern-C: the user can GLOBALLY (or per-project)
                # disable this LIVE per-answer training RPC for performance
                # without touching local logging — ``_online_training_disabled``
                # reads the two-level ``RL_ONLINE_TRAINING_DISABLED[_GLOBAL]``
                # env gate. When disabled we short-circuit the ``/rl_update``
                # POST here regardless of container reachability; the citation
                # LOG event (single compute above, Concern-D) is unaffected.
                # NOTE: this reuses the ONE compute — cosine_sims/literal_cited
                # come from ``citation_result`` (never re-embedded).
                _online_off = False
                try:
                    from claude_mcp_servers.rl_client.telemetry_writer import (
                        _online_training_disabled,
                    )
                    _online_off = _online_training_disabled()
                except Exception as exc:  # noqa: BLE001 — fall open to training
                    server.logger.debug(
                        "RL monitor %s: online-training gate probe raised (%s); "
                        "defaulting to enabled", task_id[:8], exc,
                    )
                if _online_off:
                    server.logger.debug(
                        "RL monitor %s: online RL training disabled "
                        "(RL_ONLINE_TRAINING_DISABLED[_GLOBAL]); skipping /rl_update",
                        task_id[:8],
                    )
                # v0.2.106 (owner 2026-11-12: per-project online learning is
                # OPT-IN): the citation goes to the container only for a
                # project whose RL scoring is on — the same gate the rerank
                # uses (scoring lock, then the per-project toggle, which
                # falls closed). Off = no container call at all; the
                # citation LOG above is unaffected (logs are always kept).
                _scoring_on = False
                if not _online_off:
                    try:
                        from claude_mcp_servers.rl_client.search_pipeline import (
                            _resolve_rl_enabled,
                        )
                        _scoring_on = _resolve_rl_enabled()
                    except Exception as exc:  # noqa: BLE001 — cannot confirm: off
                        server.logger.debug(
                            "RL monitor %s: RL scoring gate probe raised (%s); "
                            "skipping /rl_update", task_id[:8], exc,
                        )
                client = server._get_rl_client() if (_scoring_on and not _online_off) else None
                if (
                    client is not None
                    and ctx is not None
                    and citation_result is not None
                ):
                    nodes_packed = ctx.get("nodes") or []
                    query_emb = ctx.get("query_emb") or []
                    if nodes_packed and query_emb:
                        try:
                            resp = await client.rl_update_v3(
                                task_id=task_id,
                                nodes_packed=nodes_packed,
                                query_emb=query_emb,
                                cosine_sims=citation_result["cosine_sims"],
                                literal_cited=citation_result["literal_cited"],
                                cross_encoder_cited=None,
                                task_type="mcp_interactive",
                            )
                            if resp.ok:
                                server.logger.debug(
                                    "RL monitor %s: trained on %d nodes (transcript %s)",
                                    task_id[:8], len(nodes_packed), candidate.name[:8],
                                )
                            else:
                                server.logger.debug(
                                    "RL monitor %s: rl_update_v3 not ok (%s)",
                                    task_id[:8], resp.error or resp.skipped or "unknown",
                                )
                        except Exception as exc:
                            server.logger.debug(
                                "RL monitor %s: rl_update_v3 raised (%s); continuing",
                                task_id[:8], exc,
                            )
                # V52-N: if we fired because the sentinel was set, clear it
                # so the next PreCompact event can re-arm a fresh flush.
                # When we fired on natural threshold completion, the sentinel
                # may still be absent -- _rl_clear_force_flush handles that
                # case as a soft-fail.
                if force_flush:
                    server._rl_clear_force_flush()
                return
            # Found the right transcript but answer not complete yet — stop scanning candidates
            break

    server.logger.debug("RL monitor %s: timed out after %.0fs", task_id[:8], server._RL_MONITOR_TIMEOUT)

def _get_rl_client():
    """Lazy-build one ``RLClient`` per (active embedding, project_id) per process.

    v0.2.42 RT-1: keyed by the *current* ``ACTIVE_EMBEDDING`` env value
    rather than a bare singleton.  A mid-session flip (user switches
    embedding model via the launcher) yields a fresh client whose
    ``active_embedding`` attribute matches the new value — the old
    client stays in the dict as a tombstone for any in-flight requests
    but is never returned to new callers.

    v0.2.49: cache key now includes the resolved project_id so the
    ``X-VCT-Project-ID`` header attached to outbound rerank/update
    requests routes to the correct per-project model head in the
    vct-rl-reranker v0.2.10+ container. project_id is None on
    hub-unreachable or for free-tier hosts without a hub; the client
    in that case sends no header and the container falls back to the
    base model.

    Reads ``RL_SERVER_URL`` / ``RL_SERVER_PORT`` at first call via
    ``rl_client.client._resolve_base_url``. When neither is set,
    the client lives in "disabled mode" and every call returns the
    no-rerank fallback without touching the network.
    """
    # F-ENV (v0.2.70): resolve the active embedding the rerank request will be
    # tagged with. The container pins itself to ONE embedding tag and returns a
    # 409 ``active_embedding_mismatch`` when a request carries a different tag
    # (the audited ``qwen3`` vs ``legacy`` source mismatch). The module-level
    # ``ACTIVE_EMBEDDING`` is the HUB-RESOLVED value (via ``_config_field`` —
    # reflects the per-project Identity-tab selection); a bare
    # ``os.getenv("ACTIVE_EMBEDDING")`` ignores the hub resolution and can send
    # a stale tag that the container rejects. Prefer the resolved constant; fall
    # back to the live env (mid-session flips set the env), then to "qwen3".
    # The readiness-GATE that consumes this is module-side (NOT this code).
    current_embedding = (
        os.getenv("ACTIVE_EMBEDDING")
        or (server.ACTIVE_EMBEDDING if hasattr(server, "ACTIVE_EMBEDDING") else "")
        or "qwen3"
    )

    # v0.2.49: resolve the project_id from the cached ProjectConfig.
    # Soft-fail: on any resolver exception (hub unreachable / malformed
    # response / no config) we proceed with project_id=None, which
    # makes the client send no X-VCT-Project-ID header. The container
    # then falls back to the base model — the safe, paying-user-not-
    # cut-off behaviour. RLClient.__init__ sanitises project_id on its
    # own; passing it through unchecked is also safe.
    #
    # V52-AA (v0.2.52): the same resolver also surfaces ``rl_server_port``
    # — the per-project RL Reranker container port allocated by the
    # supervisor and persisted to ``module_ports``. We use it as a
    # fallback when the canonical ``RL_SERVER_URL`` / ``RL_SERVER_PORT``
    # env vars are unset (which they always are for MCP subprocesses on
    # the default install — the launcher deliberately does NOT propagate
    # them to ``.claude/settings.json env`` per the H.1 contract). With
    # this fallback the client transitions from "disabled mode" to
    # "wired to the supervisor-allocated container" without any env
    # ceremony. Env vars still WIN when set, preserving the existing
    # override path for tests + dev users.
    current_project_id: Optional[str] = None
    hub_rl_server_port: Optional[int] = None
    try:
        _cfg = server._try_resolve_project_config()
        if _cfg is not None:
            if getattr(_cfg, "project_id", None):
                current_project_id = _cfg.project_id
            hub_rl_server_port = getattr(_cfg, "rl_server_port", None)
    except Exception as exc:
        server.logger.debug("project_id resolve failed (%s); will send no X-VCT-Project-ID", exc)

    cache_key = (current_embedding, current_project_id)
    if cache_key in server._rl_client_instances:
        return server._rl_client_instances[cache_key]

    try:
        from claude_mcp_servers.rl_client import RLClient
        from claude_mcp_servers.rl_client.client import resolve_wired_endpoint
    except Exception as exc:
        server.logger.debug("RLClient import failed (%s); RL features disabled", exc)
        return None
    # text_dim comes from the MCP's notion of the active embedding —
    # we pull it from the EmbeddingService when available, falling back
    # to a sensible default (1024 for qwen3/arctic; legacy alias).
    # NEW-3 (v0.2.75): rl-doctor mirrors this exact resolution in
    # scripts/rl_doctor.py::_resolve_active_text_embedding — keep them in
    # sync (must match) or the doctor's negotiation probe diverges from the
    # pairing the live pipeline actually constructs.
    text_dim = 1024
    try:
        from vco_lib.embedding_service import EmbeddingService
        svc = EmbeddingService.for_project()
        try:
            text_dim = svc.text_dim
        finally:
            svc.close()
    except Exception as exc:
        server.logger.debug("EmbeddingService probe failed (%s); using default text_dim=%d", exc, text_dim)

    # V52-AA: derive base_url through the ONE shared resolver
    # (``rl_client.client.resolve_wired_base_url`` — env first, then the
    # hub-resolved ``rl_server_port``). Passing the result explicitly is
    # equivalent to what ``RLClient.__init__`` would re-resolve from env
    # alone, and adds rung (3) the env-only resolution lacks. rl_doctor
    # resolves through the SAME function, so the doctor can never report
    # "not wired" where the MCP finds the container.
    #
    # v0.2.111: an env pin (RL_SERVER_URL / RL_SERVER_PORT, e.g. a project
    # settings env left from the pre-container per-project servers) still
    # wins here, but carries the hub-resolved container as its fallback: a
    # pin that does not answer, or answers without protocol v2, is dropped at
    # negotiation for the container, with one warning naming it.
    endpoint = resolve_wired_endpoint(hub_rl_server_port)
    base_url_override = endpoint.url
    if base_url_override is not None and hub_rl_server_port and not (
        os.environ.get("RL_SERVER_URL", "").strip()
        or os.environ.get("RL_SERVER_PORT", "").strip()
    ):
        server.logger.debug(
            "RL client: env unset; using hub-resolved rl_server_port=%d",
            hub_rl_server_port,
        )

    client = RLClient(
        text_dim=text_dim,
        active_embedding=current_embedding,
        project_id=current_project_id,
        base_url=base_url_override,
        fallback_base_url=endpoint.fallback_url,
        pin_source=endpoint.source,
        pin_raw=endpoint.pin_raw,
    )
    server._rl_client_instances[cache_key] = client
    return client

def _embedding_dim_for(model: str) -> int:
    """Best-effort embedding-dim resolution from a model id.

    Used as a fallback when ``EmbeddingService.for_project()`` is
    unavailable at writer-construction time. Keeps the mapping close
    to the active set documented in CLAUDE.md (qwen3 / arctic / openai
    / codesage). Returns 1024 for unknown models (the default text-emb
    width across the orchestrator).
    """
    m = (model or "").lower()
    if "qwen3" in m:
        return 1024
    if "arctic" in m:
        return 1024
    if "codesage" in m:
        return 2048
    if "openai" in m or "text-embedding" in m:
        return 1536
    return 1024

def _extract_obj_vector(obj, target_name: str = "") -> list[float] | None:
    """Extract a Weaviate v4 object's vector for the matched named slot.

    ``obj.vector`` is a ``dict[str, list[float]]`` when the collection
    uses named vectors (the orchestrator's default — see e.g.
    `qwen3_embed`, `codesage_embed`) and an unwrapped list otherwise.
    Returns None when no vector is attached (e.g. the caller forgot
    ``include_vector=True``, or the requested slot doesn't exist).

    Used by hybrid_search + semantic_graph_search to attach `emb`
    to candidate dicts before they flow into log_retrieval (v0.2.31
    telemetry audit fix — Item 2.4).

    F-D (v0.2.70): when a ``target_name`` (the active named-vector slot,
    e.g. ``qwen3_embed``) is supplied, pull ONLY that slot. The pre-F-D
    body fell back to "first non-empty slot" when the requested slot was
    missing — which can pull a FOREIGN embedding space (e.g. a legacy
    ``ollama_embed``/arctic slot when the active model is qwen3, or a
    2048-dim codesage slot vs a 1024-dim query). Downstream ``_cosine``
    now refuses cross-dim comparisons, but the right fix is at the source:
    never hand back a vector from a slot the caller did not ask for.
    Returning None for a missing active slot is correct — the node simply
    has no comparable vector for this model, exactly like a node fetched
    without ``include_vector``. The first-slot fallback is retained ONLY
    for the slot-agnostic case (``target_name`` empty, e.g. legacy
    single-vector collections), where there is no active-slot ambiguity.
    """
    try:
        vec = getattr(obj, "vector", None)
        if vec is None:
            return None
        if isinstance(vec, dict):
            if target_name:
                # Active slot requested — pull ONLY that slot. A missing
                # active slot means "no comparable vector for this model"
                # (F-D: do NOT fall back to a foreign slot).
                v = vec.get(target_name)
            else:
                # Slot-agnostic caller (legacy single-vector mode): no
                # active-slot ambiguity, so the first non-empty slot is the
                # node's only vector. Multi-vector collections always pass a
                # target_name, so this branch never crosses embedding spaces.
                v = next((val for val in vec.values() if val), None)
        else:
            v = vec
        if v is None:
            return None
        # Coerce to a plain list of floats so downstream JSON serialization
        # doesn't choke on numpy-array-likes.
        return [float(x) for x in v]
    except Exception:
        return None

def _cosine(a, b) -> float:
    """Cosine similarity between two vectors. Returns 0.0 if either is
    zero-norm, **mismatched-length**, or non-iterable.

    F-D (v0.2.70): REFUSES on a dimension mismatch (``len(a) != len(b)``)
    by returning 0.0, making the docstring's long-standing claim true. The
    pre-F-D body did ``n = min(len(a), len(b))`` and computed cosine over
    the truncated overlap, which returns a *plausible* (~0.75) value for a
    1024-vs-2048 cross-model comparison — silently passing the 0.6 citation
    gate with garbage. The maintainer invariant is: never compare
    cross-model vectors; a length mismatch means the two embeddings live in
    different spaces (e.g. qwen3 1024 vs codesage 2048, or a node stored
    under a legacy slot vs an answer embedded with the active model), and
    the only correct answer is "no comparable signal" → 0.0.

    Pure-python — no numpy dep — so this stays usable in lean installs
    where numpy isn't pulled in transitively. Telemetry callsites
    should ALSO wrap calls in their own try/except so a bad shape
    never propagates into the rerank path (defence-in-depth).
    """
    try:
        if not a or not b:
            return 0.0
        # F-D: refuse on dimension mismatch instead of truncating. Different
        # lengths ⇒ different embedding spaces ⇒ no meaningful cosine.
        if len(a) != len(b):
            return 0.0
        n = len(a)
        if n == 0:
            return 0.0
        dot = 0.0
        na = 0.0
        nb = 0.0
        for i in range(n):
            ai = float(a[i])
            bi = float(b[i])
            dot += ai * bi
            na += ai * ai
            nb += bi * bi
        if na == 0.0 or nb == 0.0:
            return 0.0
        import math
        return float(dot / (math.sqrt(na) * math.sqrt(nb)))
    except Exception:
        return 0.0

def _get_rl_telemetry_writer():
    """Lazy-build one ``RLTelemetryWriter`` per ``(project, embedding_source)`` tuple.

    v0.2.40 F2: was a single-instance singleton; mid-session env changes
    (ACTIVE_EMBEDDING flip qwen3→arctic2, PROJECT_NAME re-resolution from
    launcher.db adopt) would silently contaminate the offline training
    corpus because the writer froze its tags at first call. Now cached
    by ``(project, embedding_source)`` so each distinct env tuple gets
    its own writer with correct tags. All cached writers share the
    process and are eligible for shutdown reset via
    ``_reset_rl_telemetry_writers()``.

    v0.2.71 Sweep-C: this is now a thin wrapper over
    ``_get_rl_telemetry_writer_for`` that resolves the ACTIVE embedding triple
    from env / EmbeddingService. The dual-log fan-out reaches the SAME
    construction body for the OTHER slot via ``_get_rl_telemetry_writer_for``
    with an explicit ``embedding_source`` override (one home).
    """
    # ---- derive the ACTIVE embedding triple (source/model/dim) ----
    #
    # v0.2.31 telemetry audit fix (Item 2.2 — was 31% blank rows): when
    # EmbeddingService probe fails AND module-level constants happen to
    # be empty (env vars present but blank — observed on a small share
    # of installs), we still want a non-empty triple so the offline
    # trainer can join cohorts cleanly. Use os.getenv with defaults at
    # the writer-construction site too, in addition to the module-level
    # constants — defence-in-depth so the writer never ships blank
    # embedding_{source,model} into the JSONL.
    #
    # v0.2.40 F2: env reads happen on every call (not just on cache
    # miss) so a mid-session ACTIVE_EMBEDDING flip produces a NEW key
    # and constructs a NEW writer rather than returning the stale one.
    # `ACTIVE_EMBEDDING` (module constant) and `os.getenv(...)` are
    # both consulted; module-constant first matches pre-F2 priority,
    # but the env fallback now picks up runtime changes.
    emb_source = server.ACTIVE_EMBEDDING or os.getenv("ACTIVE_EMBEDDING", "qwen3") or "qwen3"
    # If the env was changed at runtime, prefer the live value over the
    # frozen module constant. (Empty/unset env → fall through to constant.)
    _live_active = os.getenv("ACTIVE_EMBEDDING")
    if _live_active:
        emb_source = _live_active
    emb_model = (
        server.EMBEDDING_MODEL
        or os.getenv("EMBEDDING_MODEL", "qwen3-embedding:0.6b")
        or "qwen3-embedding:0.6b"
    )
    _live_model = os.getenv("EMBEDDING_MODEL")
    if _live_model:
        emb_model = _live_model
    emb_dim = server._embedding_dim_for(emb_model)
    try:
        from vco_lib.embedding_service import EmbeddingService
        svc = EmbeddingService.for_project()
        try:
            emb_source = svc.text_model_short_id() or emb_source
            emb_dim = svc.text_dim or emb_dim
            emb_model = svc.text_model_id or emb_model
        finally:
            svc.close()
    except Exception as exc:
        server.logger.debug("EmbeddingService probe for telemetry failed (%s); using env defaults", exc)

    return server._get_rl_telemetry_writer_for(
        emb_source, embedding_dim=emb_dim, embedding_model=emb_model
    )

def _resolve_code_embedding_triple(
    slot: str, query_emb: "list[float] | None" = None
) -> "tuple[str, int, str]":
    """Resolve the CODE embedding (source, dim, model) triple — one home.

    v0.2.73: extracted from ``_emit_code_retrieval_telemetry`` so the
    structural-telemetry emit (``_emit_code_structure_telemetry``) shares the
    exact same resolution instead of forking it. Short source derives from the
    slot; dim prefers the ACTUAL query-vector length, then the service; model
    prefers the service-resolved id, then env, then the source tag. Soft-fail
    throughout — never raises, never blocks an emit.
    """
    code_source = server._slot_short_source(slot)
    code_dim = len(query_emb) if query_emb else 0
    code_model = ""
    try:
        svc = server._get_embedding_service()
        if svc is not None:
            code_model = getattr(svc, "code_model_id", "") or ""
            if not code_dim:
                code_dim = getattr(svc, "code_dim", 0) or 0
    except Exception:  # noqa: BLE001
        pass
    if not code_model:
        # v0.2.102 W6-B2: the ONE code-model resolver, not a raw env read.
        try:
            from vco_lib.code_embed_model import resolve_code_model
            code_model = resolve_code_model(
                codegraph_prefix=getattr(server, "CODE_GRAPH_PROJECT", None) or None).model
        except Exception:  # noqa: BLE001 — a label; never blocks an emit
            code_model = ""
        code_model = code_model or code_source
    return code_source, code_dim, code_model

def _emit_code_structure_telemetry(
    *,
    query_type: str,
    target: str,
    results: "list[dict] | None",
    truncated: "bool | None" = None,
    session_id: "str | None" = None,
    unsupported_for_language: "bool | None" = None,
) -> bool:
    """v0.2.73 (RL follow-up): emit a retrieval event for ``query_code_structure``.

    Structural lookups return graph EDGES, not ranked candidates — there is no
    score, no rerank, and (deliberately) no citation staging and no
    ``answer_window.KG_SEARCH_TOOLS`` membership. The maintainer still wants
    uniform telemetry coverage across the code tools, so this emits a
    retrieval event carrying: the tool's (query_type, target) as the query
    string, per-result identity nodes (``tier="structural"``, ``score=0.0`` —
    the writer's clamp floor, honest for "unranked"), and event-level extras
    with ``retrieval_kind="code_structure"`` + the result count. Zero-result
    successes ARE emitted (a structural miss is a query-distribution signal);
    error paths are NOT (a failed tool call is not a retrieval).

    ``query_emb`` is None by design — structural queries never embed anything;
    the offline trainer's degraded/None handling already covers this shape.
    Soft-fail throughout; returns emit success.
    """
    try:
        from claude_mcp_servers.rl_client.telemetry_emit import (
            EmitValidationError,
            RetrievalEvent,
            emit_rl_event,
            new_task_id,
        )

        # v0.2.75 NEW-1: same consumer gate as the code-search emit (this
        # emit stages no citations, so only the retrieval-consumer probe
        # applies). One home: search_pipeline._retrieval_emit_has_consumer,
        # which FALLS OPEN on any probe error.
        from claude_mcp_servers.rl_client.search_pipeline import (
            _retrieval_emit_has_consumer,
        )

        if not _retrieval_emit_has_consumer():
            server.logger.debug(
                "code structure emit: no retrieval-event consumer; skipping"
            )
            return False

        rows = results if isinstance(results, list) else []
        nodes: list[dict] = []
        for i, r in enumerate(rows[:server._CODE_STRUCTURE_TELEMETRY_MAX_NODES]):
            if not isinstance(r, dict):
                continue
            # Per-branch identity fallback (mirrors the collapse helper's F1
            # lesson): callers/methods/extends → full_name or name;
            # dependencies/imports → path; composes → composed_class;
            # interactions → endpoint or raw_target; path hops → full_name.
            title = (
                r.get("full_name")
                or r.get("name")
                or r.get("path")
                or r.get("composed_class")
                or r.get("endpoint")
                or r.get("raw_target")
                or ""
            )
            if not title:
                continue
            rec: dict = {
                "title": str(title),
                "score": 0.0,
                "tier": "structural",
                "shown_rank": i,
            }
            fp = r.get("file_path") or ""
            if fp:
                rec["file_path"] = fp
            nodes.append(rec)

        # Same slot resolution the code search path uses (best-effort).
        try:
            _svc = server._get_embedding_service() if server.DUAL_EMBEDDING_ENABLED else None
            _slot = _svc.code_vector_slot if _svc is not None else "codesage_embed"
        except Exception:  # noqa: BLE001
            _slot = "codesage_embed"
        code_source, code_dim, code_model = server._resolve_code_embedding_triple(_slot)

        extras: dict = {
            "retrieval_kind": "code_structure",
            "query_type": query_type,
            "target": target,
            "result_count": len(rows),
        }
        if truncated is not None:
            extras["truncated"] = bool(truncated)
        # P2e (CG-2): the CORRECTED unsupported-for-language marker. True only
        # when the target's language is positively known to be non-Python (the
        # edge type is genuinely unsupported for it). None → omitted so a Python
        # zero-caller result isn't mislabeled in the offline training corpus.
        if unsupported_for_language is not None:
            extras["unsupported_for_language"] = bool(unsupported_for_language)

        ev = RetrievalEvent(
            query=f"{query_type}:{target}",
            query_emb=None,
            embedding_source=code_source,
            embedding_dim=code_dim,
            embedding_model=code_model,
            nodes=nodes,
            task_id=new_task_id(),
            task_type="code_structure",
            session_id=session_id,
            rl_used=False,
            extras=extras,
        )

        def _structure_writer_factory():
            return server._get_rl_telemetry_writer_for(
                code_source, embedding_dim=code_dim, embedding_model=code_model,
            )

        try:
            return emit_rl_event(ev, writer_factory=_structure_writer_factory)
        except EmitValidationError as exc:
            server.logger.debug("code structure emit validation failed (%s)", exc)
            return False
    except Exception as exc:  # noqa: BLE001 — telemetry never breaks the tool
        server.logger.debug("code structure emit failed (%s)", exc)
        return False

def _code_node_text_for_reembed(props: dict) -> str:
    """Return the richest re-embeddable code text from a candidate's properties.

    G3 (2026-07-22): the CLI code path (``query_code_graph.py``, out of the MCP's
    scope) fetches candidates WITHOUT ``include_vector``, so ``n_emb`` never
    reaches the shared emitter → code_hook/code_cli events carried NO node
    embeddings and the offline trainer skipped ~40% of the retrieval corpus. The
    in-scope fix recovers the vector by RE-EMBEDDING the candidate's stored code
    text (the same "regenerate from text" recovery the KG path uses via
    _rl_refetch_node_vector). Preference order mirrors what the analyzer embeds:
    the full body, then class body, then the module/api summary, then the
    signature/name as a last resort. Returns "" when no text is available (the
    caller then leaves the node vector-less, unchanged behaviour).
    """
    if not isinstance(props, dict):
        return ""
    for field in (
        "function_body",
        "class_body",
        "module_summary",
        "api_description",
        "signature",
        "full_name",
    ):
        val = props.get(field)
        if val and isinstance(val, str) and val.strip():
            return val
    return ""


# R2-6: per-emit recovery budget for the code-node vector re-embed loop. The
# recovery runs on the SYNCHRONOUS hook/CLI path (query_code_graph.py invokes
# _emit_code_retrieval_telemetry inline, inside the PreToolUse hook's window),
# so an unbounded sequential re-embed loop reintroduces the "lock on retrieval"
# class v0.2.73 fixed: a cold/hung code-embed backend (model cold-load 10-60 s is
# routine at session start) × `limit` nodes could stall a hook for minutes. Since
# the CLI now fetches include_vector (R2-6), the dominant path carries n_emb for
# free and this recovery is the rare residual — bound it hard so even the residual
# can never lock. Both knobs are env-tunable for ops.
_RL_CODE_RECOVER_MAX_ENV = "RL_CODE_RECOVER_MAX_NODES"
_RL_CODE_RECOVER_MAX_DEFAULT = 8  # at most N re-embeds per emit (skip the rest)
_RL_CODE_RECOVER_DEADLINE_ENV = "RL_CODE_RECOVER_DEADLINE_S"
_RL_CODE_RECOVER_DEADLINE_DEFAULT_S = 5.0  # total wall-clock cap across the loop


def _rl_code_recover_budget() -> "tuple[int, float]":
    """Resolve (max_nodes, deadline_seconds) for the recovery loop from env,
    falling back to conservative defaults. Malformed env values fall back
    silently (a bad tunable must never widen the budget or crash the emit)."""
    from vco_lib.env_values import env_float, env_int  # noqa: PLC0415

    # A negative count is clamped to 0 (= never recover), as before.
    max_nodes = env_int(_RL_CODE_RECOVER_MAX_ENV, _RL_CODE_RECOVER_MAX_DEFAULT,
                        minimum=0, clamp=True)
    deadline = env_float(_RL_CODE_RECOVER_DEADLINE_ENV, _RL_CODE_RECOVER_DEADLINE_DEFAULT_S)
    # Clamp to sane floors so a zero/negative tunable can't disable the recovery
    # unintentionally (0 max = never recover; but a negative deadline must not
    # loop forever — treat <=0 as "no deadline gate", the count gate still bounds).
    return max_nodes, deadline


def _rl_recover_code_node_vectors(nodes: list[dict], survivors: list[dict]) -> int:
    """Attach ``n_emb`` to code nodes that lack it by re-embedding their text.

    G3 (2026-07-22). ONE home for code-node vector recovery, called by the shared
    ``_emit_code_retrieval_telemetry`` so BOTH the MCP path (already carries
    ``n_emb`` from include_vector — this is then a no-op) and the CLI/hook path
    (no vector) reach a trainable event through the SAME emitter — no per-path
    copy of the recovery logic. Re-embeds via the code embedding service in the
    ACTIVE code slot's space (so the recovered vector is same-space as the
    event's embedding triple and the offline cosine is meaningful).

    R2-6 per-emit budget: since this runs on the SYNCHRONOUS hook/CLI path, the
    loop is HARD-bounded — at most ``max_nodes`` re-embeds AND a total wall-clock
    deadline; whatever is left is skipped-and-logged (left vector-less, exactly
    the prior best-effort behaviour) rather than stalling the hook. The CLI now
    fetches include_vector (R2-6), so this recovery is the rare residual it was
    designed to be. Budget knobs: ``RL_CODE_RECOVER_MAX_NODES`` (default 8),
    ``RL_CODE_RECOVER_DEADLINE_S`` (default 5.0).

    Gated + soft-fail: only fires for nodes that GENUINELY lack ``n_emb``; a
    missing embedding service, an un-embeddable node (no text), or an embed error
    just leaves that node vector-less (the prior behaviour) — never raises into
    search. ``survivors`` carries each candidate's raw properties (``_p``); the
    parallel ``nodes`` list is the emitter's per-node records (same order/length).

    Returns the count of nodes whose vector was recovered (for telemetry/logging).
    """
    import time as _time

    # Fast path: every node already has a vector (the MCP / CLI include_vector path).
    if all(isinstance(n, dict) and n.get("n_emb") for n in nodes):
        return 0
    try:
        svc = server._get_embedding_service()
    except Exception:  # noqa: BLE001
        svc = None
    if svc is None or not hasattr(svc, "embed_code"):
        return 0

    max_nodes, deadline_s = _rl_code_recover_budget()
    if max_nodes <= 0:
        return 0  # budget disables recovery entirely
    start = _time.monotonic()

    recovered = 0
    attempted = 0
    skipped_budget = 0
    for rec, cand in zip(nodes, survivors):
        if not isinstance(rec, dict) or rec.get("n_emb"):
            continue
        props = cand.get("_p") if isinstance(cand, dict) else None
        text = _code_node_text_for_reembed(props or {})
        if not text:
            continue
        # Per-emit budget: stop once EITHER the count cap or the wall-clock
        # deadline is hit — skip the rest (leave vector-less, as before) so a
        # cold/hung backend can never lock the synchronous hook.
        if attempted >= max_nodes:
            skipped_budget += 1
            continue
        if deadline_s > 0 and (_time.monotonic() - start) >= deadline_s:
            skipped_budget += 1
            continue
        attempted += 1
        try:
            vec = svc.embed_code(text)
        except Exception as exc:  # noqa: BLE001 — recovery is best-effort
            server.logger.debug("code n_emb recovery embed failed (%s)", exc)
            continue
        if vec:
            rec["n_emb"] = list(vec)
            recovered += 1
    if recovered or skipped_budget:
        server.logger.debug(
            "code retrieval emit: recovered %d/%d node vector(s) via re-embed "
            "(%d skipped by per-emit budget max=%d deadline=%.1fs)",
            recovered, len(nodes), skipped_budget, max_nodes, deadline_s,
        )
    return recovered


def _emit_code_retrieval_telemetry(
    *,
    query: str,
    query_emb: "list[float] | None",
    survivors: list[dict],
    limit: int,
    slot: str,
    task_type: str = "code_search",
    retrieval_floor: "float | None" = None,
    post_rerank_floor: "float | None" = None,
    anchor_present: bool = False,
    scope: str = "",
    session_id: "str | None" = None,
    task_id: "str | None" = None,
) -> bool:
    """v0.2.73 RL-2: emit a retrieval event for the CODE search path.

    ONE home shared by the MCP tool (``search_code_graph``) and the CLI
    (``query_code_graph.py search_by_concept`` — hooks route through it), so
    the code path stops being a telemetry black hole (pre-RL-2 it emitted
    ZERO events: no queries, no ``_boost`` diagnostics, no floors — the RL
    corpus was KG-only).

    Per-node record: title = ``full_name`` (or the per-collection identity
    fallback), fused score (clamped by the writer), tier = the score-tier the
    renderer applied (``_tier``), shown_rank = final order, plus the code
    diagnostics ``collection`` / ``file_path`` / ``rerank_score`` /
    ``boost_delta`` / ``boost_signals`` / ``chunks_matched``. Event-level
    ``extras`` carries the resolved floors + anchor presence + scope;
    ``rl_used=False`` always (the code rerank is the deterministic
    relationship rerank, not the RL container).

    The writer is resolved for the CODE embedding triple (slot-derived short
    source + the ACTUAL query-vector dim) so these events partition into
    their own cohort and never contaminate the text-embedding corpus.

    v0.2.73 RL-2b: code retrievals now ALSO stage citation ctx — when
    survivors carry per-node vectors (``n_emb``, fetched with the candidates
    via ``include_vector`` in the MCP path), the helper stages a pending file
    (``source="hook"``, drain-owned — no in-process monitor for code) marked
    ``retrieval_kind="code"`` so ``citation_compute`` embeds the answer in
    the CODE model space and writes via the code-slot writer. Callers without
    vectors (the CLI today) stage nothing — behaviour is unchanged for them.
    ``task_id`` may be supplied by the caller; the SAME id is used for the
    retrieval event and the staged citation ctx so the pair joins in the
    corpus. Soft-fail throughout; returns emit success.

    v0.2.75 NEW-1: honours the v0.2.73 Concern-A opt-out COMPUTE gates the
    KG path already had — citation staging is gated on
    ``_should_capture_citations`` and the event build+emit on
    ``_retrieval_emit_has_consumer`` (both reused from search_pipeline,
    both falling OPEN on probe errors).
    """
    try:
        from claude_mcp_servers.rl_client.telemetry_emit import (
            EmitValidationError,
            RetrievalEvent,
            emit_rl_event,
            new_task_id,
        )

        # v0.2.75 NEW-1: the code path bypassed BOTH v0.2.73 Concern-A opt-out
        # gates — it staged the citation pending file unconditionally whenever
        # nodes carried ``n_emb`` (so the turn-end drain embedded the answer in
        # the CODE model space for a result nothing consumed) AND built + posted
        # the retrieval event the writer would drop at its boundary anyway.
        # Reuse the KG path's consumer probes (one concern, one home —
        # search_pipeline owns them; lazy import, no cycle: search_pipeline
        # only lazy-imports weaviate_mcp.server at call time).
        #
        # ``rl_enabled=False`` for the capture gate is deliberate, not a
        # shortcut: the online ``/rl_update_v3`` consumer exists ONLY on the KG
        # monitor path — the code-citation drain never POSTs training updates
        # (sole rl_update_v3 caller is ``_rl_answer_monitor``), so a code
        # citation's consumers are exactly the local hub write + the upload
        # queue. Passing a real rl_enabled would re-create the over-capture
        # NEW-1 fixes for a logging-off Pro user. Flip to the real value if a
        # code online-training consumer ever lands.
        #
        # FALL OPEN preserved: both probes return True on any import/read
        # error (over-collect, never drop a paying user's corpus).
        from claude_mcp_servers.rl_client.search_pipeline import (
            _retrieval_emit_has_consumer,
            _should_capture_citations,
        )

        capture_citations = _should_capture_citations(False)
        emit_has_consumer = _retrieval_emit_has_consumer()
        if not capture_citations and not emit_has_consumer:
            server.logger.debug(
                "code retrieval emit: no consumer (local logging off + no "
                "upload consent); skipping build + staging + emit"
            )
            return False

        nodes: list[dict] = []
        # G3: keep the source candidate aligned index-for-index with ``nodes`` so
        # the vector-recovery pass below re-embeds the RIGHT node's text even when
        # some candidates are skipped (no title). Zipping ``nodes`` with
        # ``survivors`` directly would misalign after any skip.
        node_sources: list[dict] = []
        for i, c in enumerate(survivors):
            if not isinstance(c, dict):
                continue
            p = c.get("_p") or {}
            coll = c.get("_c", "")
            title = (
                p.get("full_name")
                or p.get("path")
                or p.get("endpoint")
                or p.get("file_path")
                or ""
            )
            if not title:
                continue
            rec: dict = {
                "title": title,
                "score": c.get("_s", 0.0),
                "tier": str(c.get("_tier") or "top_k"),
                "shown_rank": i,
                "collection": coll,
            }
            fp = p.get("file_path") or p.get("path") or ""
            if fp:
                rec["file_path"] = fp
            if c.get("_rerank") is not None:
                rec["rerank_score"] = c.get("_rerank")
            boost = c.get("_boost")
            if isinstance(boost, dict):
                if boost.get("delta") is not None:
                    rec["boost_delta"] = boost.get("delta")
                if boost.get("signals"):
                    rec["boost_signals"] = boost.get("signals")
            if c.get("chunks_matched") is not None:
                rec["chunks_matched"] = c.get("chunks_matched")
            # v0.2.73 RL-2b: carry the per-node stored vector (attached by the
            # candidate fetch via include_vector) so the retrieval event has
            # the same unified-target shape as KG events AND citation staging
            # below has real vectors to cosine against.
            if c.get("n_emb"):
                rec["n_emb"] = c["n_emb"]
            nodes.append(rec)
            node_sources.append(c)

        if not nodes:
            return False

        # G3 (2026-07-22): recover per-node vectors for candidates that reached
        # here WITHOUT one (the CLI/hook code path fetches no include_vector, so
        # its survivors carry text but no ``n_emb``). ONE recovery home here in
        # the shared emitter — re-embeds the node's stored code text in the active
        # code slot so code_hook/code_cli events become trainable (they carried
        # zero node embeddings before, and the offline trainer skips a node with
        # no ``emb``/``n_emb``). No-op when every node already has a vector (the
        # MCP include_vector path) or when the embed service is down. ``node_sources``
        # is aligned index-for-index with ``nodes`` (both skip title-less candidates).
        try:
            _rl_recover_code_node_vectors(nodes, node_sources)
        except Exception as exc:  # noqa: BLE001 — recovery never breaks the emit
            server.logger.debug("code n_emb recovery raised (%s)", exc)

        # CODE embedding triple: slot-derived short source, the query
        # vector's ACTUAL dim, and the service-resolved model id when
        # available. Falls back to env — never blocks the emit.
        code_source, code_dim, code_model = server._resolve_code_embedding_triple(
            slot, query_emb
        )

        extras: dict = {"retrieval_kind": "code", "anchor": bool(anchor_present)}
        if scope:
            extras["scope"] = scope
        if retrieval_floor is not None:
            extras["retrieval_floor"] = retrieval_floor
        if post_rerank_floor is not None:
            extras["post_rerank_floor"] = post_rerank_floor

        _task_id = task_id or new_task_id()

        # v0.2.73 RL-2b: stage the citation ctx BEFORE the emit (mirrors
        # rerank_and_emit's ordering — staging never depends on emit
        # success). No-op when no node carries a vector.
        # v0.2.75 NEW-1: gated on the citation-capture probe so an opted-out
        # user's drain never answer-embeds for a result nothing reads.
        if capture_citations:
            try:
                server._stage_code_citation_pending(
                    task_id=_task_id,
                    nodes=nodes,
                    query=query,
                    query_emb=query_emb,
                    code_source=code_source,
                    code_dim=code_dim,
                    code_model=code_model,
                    task_type=task_type,
                    session_id=session_id,
                )
            except Exception as exc:  # noqa: BLE001 — staging never breaks search
                server.logger.debug("code citation staging failed (%s)", exc)

        # v0.2.75 NEW-1: the retrieval event's only sinks are the local hub
        # write + the upload queue — skip the build + POST when neither exists
        # (the writer would drop it at its boundary anyway).
        if not emit_has_consumer:
            return False

        ev = RetrievalEvent(
            query=query,
            query_emb=query_emb,
            embedding_source=code_source,
            embedding_dim=code_dim,
            embedding_model=code_model,
            nodes=nodes,
            task_id=_task_id,
            task_type=task_type,
            session_id=session_id,
            rl_used=False,
            extras=extras,
        )

        def _code_writer_factory():
            return server._get_rl_telemetry_writer_for(
                code_source, embedding_dim=code_dim, embedding_model=code_model,
            )

        try:
            return emit_rl_event(ev, writer_factory=_code_writer_factory)
        except EmitValidationError as exc:
            server.logger.debug("code retrieval emit validation failed (%s)", exc)
            return False
    except Exception as exc:  # noqa: BLE001 — telemetry never breaks search
        server.logger.debug("code retrieval emit failed (%s)", exc)
        return False

def _stage_code_citation_pending(
    *,
    task_id: str,
    nodes: list[dict],
    query: str,
    query_emb: "list[float] | None",
    code_source: str,
    code_dim: int,
    code_model: str,
    task_type: str,
    session_id: "str | None" = None,
) -> "Path | None":
    """v0.2.73 RL-2b: stage the CODE citation ctx as a drain-owned pending file.

    Mirrors the KG path's ``search_pipeline._populate_citation_cache`` staging
    (same ``citation_pending.stage_pending`` single home, same ctx shape) with
    the code-specific differences named explicitly:

      * ``retrieval_kind="code"`` marks the ctx so ``citation_compute`` embeds
        the answer window in the CODE model space (``svc.embed_code``) and
        writes via the code-slot writer — a text-model answer embedding
        cosined against a CodeSage node vector is cross-space garbage that
        the ``_cosine`` dim-guard would zero out anyway.
      * ``source="hook"`` ALWAYS — the code path spawns NO in-process monitor,
        so the turn-end Stop-hook drain owns every code pending file (the
        "mcp" tag is reserved for monitor-owned files that self-delete).
      * ``active_model`` is the CODE model id, so the drain's chunker preset
        resolves against the right model family.

    No-op (returns None) when no node carries ``n_emb`` — a ctx without
    vectors can never produce a citation, so staging it would only feed the
    unscored ledger. Soft-fail throughout; returns the staged path or None.
    """
    if not any(isinstance(n, dict) and n.get("n_emb") for n in nodes):
        return None
    try:
        from claude_mcp_servers.rl_client.citation_pending import stage_pending
        from claude_mcp_servers.rl_client.telemetry_emit import resolve_session_id

        project_id_for_cache = None
        try:
            _cfg = server._try_resolve_project_config()
            if _cfg is not None:
                project_id_for_cache = getattr(_cfg, "project_id", None)
        except Exception:  # noqa: BLE001
            pass
        _staged_session = resolve_session_id(session_id or "")
        ctx_dict = {
            "nodes": nodes,
            "query_emb": list(query_emb) if query_emb else None,
            "active_model": code_model,
            "embedding_source": code_source,
            "embedding_dim": code_dim,
            "project_id": project_id_for_cache,
            # Same resolution the KG stage uses (getattr(srv, "PROJECT_NAME")
            # there) — server.py has no module-level PROJECT_NAME, so the env
            # is the actual source; empty string is the accepted degrade.
            "project_name": globals().get("PROJECT_NAME")
            or os.getenv("PROJECT_NAME", ""),
            "task_type": task_type,
            "session_id": _staged_session,
            # The marker citation_compute branches on (embed_code + code
            # writer). Kept as a ctx field (not inferred from the source
            # tag) because qwen3 can legitimately serve as BOTH the text
            # and the code model on mid-tier hardware.
            "retrieval_kind": "code",
        }
        return stage_pending(
            session_id=_staged_session,
            task_id=task_id,
            seq=None,
            query=query,
            ctx=ctx_dict,
            source="hook",
        )
    except Exception as exc:  # noqa: BLE001 — staging never breaks search
        server.logger.debug("_stage_code_citation_pending failed (%s)", exc)
        return None

# ---------------------------------------------------------------------------
# W3R-9 (v0.2.102): the telemetry writer's project identity must be STABLE.
#
# Pre-fix, a transient hub-config miss in the long-lived MCP process made
# ``_get_rl_telemetry_writer_for`` fall back to the env display name with
# ``project_id=None`` — and the writer cache then PINNED that identity for
# the rest of the process. Live rows showed the split: a project's DISPLAY
# name (project_id NULL) beside its SLUG (project_id set), written by the
# same install on the same days. Those rows are stranded from every
# project_id-keyed cohort partition.
#
# The fix, in precedence order (no silent identity change — each fallback is
# logged):
#   1. hub-resolved config (unchanged), which is ALSO remembered — in this
#     process and on disk keyed by project root;
#   2. the LAST RESOLVED identity for the SAME project root (this process
#     first, then the cross-process cache) — an MCP process serves exactly
#     one project, so a transient miss must stamp what a resolved call would,
#     and a process that serves several roots never stamps ANOTHER root's
#     identity (the in-process memory is keyed by root, like the disk cache);
#   3. the env display-name fallback (unchanged), now logged at WARNING once
#     per process because it stamps project_id=NULL.
#
# A stale cached ``project_id`` whose project row was deleted fails the
# rl_events FK at insert time; the hub answers 422 ``unknown_project_id`` and
# the writer side DROPS that cached identity (in-process, on disk, and the
# writer cache) and re-resolves on the next emit, so a deleted-and-
# re-registered project does not lose events for the rest of the TTL
# (batch-8 review follow-up). The TTL bounds only the case where the hub
# never answers at all; the entry is refreshed on every successful resolve.
#
# Hermeticity: the whole mechanism is OFF when ``VCT_DISABLE_HUB_RESOLVER``
# is set — the same flag that makes ``_try_resolve_project_config`` return
# None for test fixtures. That flag's contract is "pure env-fallback
# behavior", and a remembered hub identity would break it (a cache entry
# written by one test would steer every later test resolving under the same
# project root in the shared session state dir).
_LAST_GOOD_BY_ROOT: "dict[str, dict]" = {}
_IDENTITY_FALLBACK_WARNED = False
_IDENTITY_CACHE_NAME = "rl_project_identity_cache.json"
IDENTITY_CACHE_TTL_ENV = "VCO_RL_IDENTITY_CACHE_TTL_S"
_IDENTITY_CACHE_TTL_DEFAULT_S = 30.0 * 86400.0


def _identity_cache_disabled() -> bool:
    return bool(os.environ.get("VCT_DISABLE_HUB_RESOLVER"))


def _identity_cache_ttl_s() -> float:
    from vco_lib.env_values import env_float  # noqa: PLC0415 — the one env-float reader

    return env_float(IDENTITY_CACHE_TTL_ENV, _IDENTITY_CACHE_TTL_DEFAULT_S)


def _identity_cache_path():
    """``<vct_root>/rl_project_identity_cache.json`` (machine-level state)."""
    from vco_lib.paths import vct_root_dir

    return vct_root_dir() / _IDENTITY_CACHE_NAME


def _identity_from_cfg(cfg) -> dict:
    """Project tag + id from a resolved ProjectConfig, in the canonical order
    (slug → code-graph project → display name)."""
    return {
        "project": (
            getattr(cfg, "project_slug", "")
            or getattr(cfg, "code_graph_project", "")
            or getattr(cfg, "project_display_name", "")
            or ""
        ),
        "project_id": getattr(cfg, "project_id", None),
    }


def _remember_project_identity(cfg) -> None:
    """Remember a hub-resolved identity in-process AND on disk (keyed by the
    project root), so a later transient resolve miss — in this process or a
    future hook/CLI process — reuses it instead of splitting the cohort.
    Best-effort; never raises."""
    import json as _json
    import time as _time

    if _identity_cache_disabled():
        return
    ident = _identity_from_cfg(cfg)
    if not ident["project"]:
        return
    try:
        root, _kind = server._resolution_context()
    except Exception:  # noqa: BLE001 — no root, no key; nothing to key the memory by
        return
    key = str(root)
    if _LAST_GOOD_BY_ROOT.get(key) == ident:
        return  # already remembered this identity for this root in this process
    _LAST_GOOD_BY_ROOT[key] = ident
    try:
        from vco_lib.atomic import atomic_write_json, exclusive_file_lock

        path = _identity_cache_path()
        with exclusive_file_lock(path.with_name(path.name + ".lock"), timeout_s=1.0):
            state: dict = {}
            try:
                raw = _json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state = raw
            except (OSError, ValueError):
                state = {}
            state.setdefault("roots", {})[key] = {
                **ident,
                "ts_ms": int(_time.time() * 1000),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, state)
    except Exception as exc:  # noqa: BLE001 — the cache is a hint, never a failure
        server.logger.debug("RL identity cache write failed (%s)", exc)


def _cached_project_identity() -> "dict | None":
    """The last RESOLVED identity for THIS project root — this process first,
    then the cross-process cache — or None. Freshness-bounded by
    ``VCO_RL_IDENTITY_CACHE_TTL_S`` (default 30 days)."""
    import json as _json
    import time as _time

    if _identity_cache_disabled():
        return None
    try:
        root, _kind = server._resolution_context()
    except Exception:  # noqa: BLE001
        return None
    key = str(root)
    in_process = _LAST_GOOD_BY_ROOT.get(key)
    if in_process is not None:
        return in_process
    try:
        entry = (
            _json.loads(_identity_cache_path().read_text(encoding="utf-8"))
            .get("roots", {})
            .get(key)
        )
        if not isinstance(entry, dict) or not entry.get("project"):
            return None
        ts_ms = entry.get("ts_ms")
        if not isinstance(ts_ms, (int, float)):
            return None
        age_s = _time.time() - float(ts_ms) / 1000.0
        if age_s > _identity_cache_ttl_s():
            return None
        ident = {"project": entry["project"], "project_id": entry.get("project_id")}
        _LAST_GOOD_BY_ROOT[key] = ident
        server.logger.info(
            "RL telemetry: hub config unresolved; reusing the last resolved "
            "project identity for this root (project=%r, %.0f h old) — set "
            "%s to tune the freshness bound",
            ident["project"], age_s / 3600.0, IDENTITY_CACHE_TTL_ENV,
        )
        return ident
    except Exception:  # noqa: BLE001 — no cache, no identity
        return None


def invalidate_project_identity(project_id: str) -> None:
    """Drop every cached writer identity carrying ``project_id`` (batch-8
    review follow-up to W3R-9).

    Called by ``rl_client.hub_writer`` when the hub REJECTS an event with 422
    ``unknown_project_id`` — the rl_events FK fired, so the cached id's
    project row is gone (project deleted / re-registered). The stale identity
    is removed from all three caches (in-process last-good, the on-disk cache,
    the writer cache), so the NEXT emit re-resolves the project config from
    the hub — which is up, it just answered — and stamps the fresh identity
    instead of losing events for the rest of the cache TTL. Never raises.
    """
    if not project_id:
        return
    # ``server`` goes through the lazy proxy — attribute access IMPORTS the
    # whole server module when none is loaded. In a light hook/child process
    # that is a heavy side effect on a telemetry failure path, and with no
    # server loaded there is no writer cache to evict anyway — so resolve the
    # loaded-check ONCE, up front, and gate every ``server.`` touch on it.
    _main_file = (getattr(_sys.modules.get("__main__"), "__file__", "") or "").replace(
        "\\", "/"
    )
    _server_loaded = _main_file.endswith("weaviate_mcp/server.py") or any(
        name in _sys.modules for name in _SERVER_MOD_NAMES
    )
    try:
        doomed_roots = [
            root for root, ident in _LAST_GOOD_BY_ROOT.items()
            if ident.get("project_id") == project_id
        ]
        for root in doomed_roots:
            _LAST_GOOD_BY_ROOT.pop(root, None)
        if _server_loaded:
            doomed_keys = [
                key for key, w in server._rl_telemetry_writers.items()
                if getattr(w, "_project_id", None) == project_id
            ]
            for key in doomed_keys:
                server._rl_telemetry_writers.pop(key, None)
        import json as _json

        from vco_lib.atomic import atomic_write_json, exclusive_file_lock

        path = _identity_cache_path()
        if path.exists():
            with exclusive_file_lock(path.with_name(path.name + ".lock"), timeout_s=1.0):
                try:
                    state = _json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(state, dict):
                        state = {}
                except (OSError, ValueError):
                    state = {}
                roots = state.get("roots") or {}
                for root in [r for r, e in roots.items()
                             if isinstance(e, dict) and e.get("project_id") == project_id]:
                    roots.pop(root, None)
                atomic_write_json(path, state)
        if _server_loaded:
            _log = server.logger
        else:
            import logging as _logging

            _log = _logging.getLogger(__name__)
        _log.warning(
            "RL telemetry: hub rejected project_id=%r as unknown (project "
            "deleted or re-registered) — dropped the cached identity; the "
            "next event re-resolves the project config",
            project_id,
        )
    except Exception as exc:  # noqa: BLE001 — invalidation must never break a write path
        _log = server.logger if _server_loaded else None
        if _log is None:
            import logging as _logging

            _log = _logging.getLogger(__name__)
        _log.debug("RL identity invalidation failed (%s)", exc)



def _get_rl_telemetry_writer_for(
    embedding_source: str,
    *,
    embedding_dim: int = 0,
    embedding_model: str = "",
):
    """Lazy-build / lookup the ``RLTelemetryWriter`` for an EXPLICIT slot triple.

    v0.2.71 Sweep-C: factored out of ``_get_rl_telemetry_writer`` so BOTH the
    active path (which resolves the live triple then delegates here) AND the
    dual-log fan-out (which passes the OTHER slot's triple) share ONE
    construction body. The per-``(project, embedding_source)`` cache
    (``_rl_telemetry_writers``) already isolates the two writers, so the
    second (other-slot) writer is just a second cache entry — no new caching
    code. The project tag is resolved the SAME way the active path always did
    (hub-resolved slug, env fallback) — it is identical for both slots since
    the two events describe the SAME retrieval in two embedding spaces.

    Args:
        embedding_source: Short source tag (``qwen3`` / ``arctic`` / ``openai``
            / ``codesage`` / ``legacy``) that partitions the offline corpus.
        embedding_dim: Vector dim for this source; 0 → resolve from
            ``embedding_model`` via ``_embedding_dim_for``.
        embedding_model: Full model id for this source (e.g.
            ``qwen3-embedding:0.6b``). Empty → kept empty (writer ships the
            source tag, which is the indexed cohort key).
    """
    # V52-AC contract: the ONLY no-write exit is the RLTelemetryWriter
    # import-failure path (lean install / shim test contexts) — soft-skip with a
    # DEBUG log so callers degrade gracefully rather than crash every search.
    # Lazy import keeps the server.py → rl_client edge off the module-load path
    # (rl_client lazy-imports back into server.py). v0.2.71 Sweep-C: this guarded
    # import was inadvertently dropped during the writer-factory extraction WIP;
    # it is restored here in the shared body so BOTH the active path and the
    # dual-log other-slot path inherit the soft-fail contract.
    try:
        from claude_mcp_servers.rl_client import RLTelemetryWriter
    except Exception as exc:
        server.logger.debug("RLTelemetryWriter import failed (%s); telemetry disabled", exc)
        return None

    emb_source = embedding_source or "qwen3"
    emb_model = embedding_model or ""
    emb_dim = embedding_dim or server._embedding_dim_for(emb_model)

    # ---- derive the project tag ----
    #
    # v0.2.21 Step 18: prefer the hub-resolved project slug/display name,
    # falling back to PROJECT_NAME / KG_COLLECTION env (historical
    # precedence) when the hub is unreachable.
    #
    # v0.2.28 (2026-05-23): canonicalize to the project SLUG when
    # available — the stable, machine-derived identifier (e.g.
    # "orchestrator-root", "vco-dev"). Pre-v0.2.28 the writer used
    # `project_display_name` first, which produced 4 distinct values
    # for the SAME project across the migration history (per the
    # rl-logging-audit-report-2026-05-23 finding #3: "Claude",
    # "VibeCoded Orchestrator", "VibeCodedOrchestrator", "VCODev" all
    # ended up in the JSONL as separate cohorts despite being one
    # project). Slugs are canonical, lowercase, hyphen-separated, and
    # match what the launcher's `list_rl_global_training_source_projects`
    # uses as the cohort key — so cohort analysis at training time can
    # join cleanly.
    project = ""
    project_id = None
    _cfg_for_telemetry = server._try_resolve_project_config()
    if _cfg_for_telemetry is not None:
        # W3R-9: a successful resolve is remembered (in-process + on disk) so
        # a later TRANSIENT miss reuses this exact identity instead of
        # stamping the env display name with project_id=NULL.
        _remember_project_identity(_cfg_for_telemetry)
        project = (
            _cfg_for_telemetry.project_slug
            or _cfg_for_telemetry.code_graph_project
            or _cfg_for_telemetry.project_display_name
            or ""
        )
        project_id = _cfg_for_telemetry.project_id
    else:
        # W3R-9: transient hub-config miss — reuse the LAST RESOLVED identity
        # for this project root (an MCP process serves exactly one project),
        # never a different one.
        _ident = _cached_project_identity()
        if _ident is not None:
            project = _ident["project"]
            project_id = _ident.get("project_id")
    if not project:
        # Env-fallback path also canonicalizes via sanitize_for_weaviate_class
        # so multi-workspace setups (same project opened with different env
        # casing/spacing) still produce one cohort.
        raw_name = os.getenv("PROJECT_NAME", "") or os.getenv("KG_COLLECTION", "")
        if raw_name:
            try:
                from vco_lib.project_init import sanitize_for_weaviate_class
                project = sanitize_for_weaviate_class(raw_name)
            except Exception:
                project = raw_name
        if project:
            # W3R-9: this fallback stamps project_id=NULL — visible, not silent.
            global _IDENTITY_FALLBACK_WARNED
            if not _IDENTITY_FALLBACK_WARNED:
                _IDENTITY_FALLBACK_WARNED = True
                server.logger.warning(
                    "RL telemetry writer: hub project config unresolved and no "
                    "remembered identity for this project root — events will be "
                    "stamped project=%r with project_id=NULL until the hub "
                    "resolves (they will not join the project_id cohort)",
                    project,
                )

    # ---- look up / construct the writer for this key ----
    key = (project, emb_source)
    writer = server._rl_telemetry_writers.get(key)
    if writer is not None:
        return writer
    # V52-J Edit 1 (2026-06-09): also pass project_id resolved above.
    # Pre-fix, project_id was never threaded through → 100% NULL in
    # launcher.db rl_events.project_id (see telemetry_emit.py module
    # docstring for the pre-v0.2.52 baseline).
    writer = RLTelemetryWriter(
        project=project,
        project_id=project_id,
        embedding_source=emb_source,
        embedding_dim=emb_dim,
        embedding_model=emb_model,
    )
    server._rl_telemetry_writers[key] = writer
    return writer

def _other_model_for_source(other_source: str) -> str:
    """Map a short embedding-source tag to a concrete model id (best-effort).

    v0.2.71 Sweep-C. Used by the dual-log other-slot embed when the staged ctx
    did not carry an explicit ``other_embedding_model``. Mirrors the canonical
    family→model mapping the rest of the orchestrator uses (qwen3 is the
    default-text model; arctic / openai are the alternates a dual-write install
    keeps populated). Unknown tags fall through to the qwen3 default so the
    embed call still produces a comparable-space vector rather than raising.
    """
    s = (other_source or "").lower()
    if "qwen3" in s:
        return "qwen3-embedding:0.6b"
    if "arctic" in s:
        return "snowflake-arctic-embed2"
    if "openai" in s:
        return os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
    return "qwen3-embedding:0.6b"

def _embed_text_in_other_model(
    svc, text: str, other_source: str, other_model: str = ""
) -> "list[float] | None":
    """Embed ONE text in a NON-active model's space (v0.2.71 Sweep-C).

    The dual-log other-slot citation compute re-embeds the answer chunks in the
    OTHER model's space so the cosine it logs against the OTHER slot's per-node
    vectors lives in the same space (a cross-space cosine is meaningless). This
    reuses the SAME backend adapters ``EmbeddingService.embed_text_all_configured``
    drives its secondary fan-out through — ``svc.ollama.embed`` for the local model server
    families (qwen3 / arctic / legacy) and ``svc.openai.embed`` for the OpenAI
    slot — so a stored dual-write vector and an on-the-fly other-slot embed come
    from the identical backend path (no third embed implementation).

    Returns the vector, or None on soft-fail (empty text / backend down / unknown
    source). The ONE exception it raises is ``ChunkOverflowError`` when the
    model refuses the text for length (v0.2.106): the citation compute splits
    that answer chunk into pieces (``citation_compute._embed_answer_pieces``)
    instead of dropping it; the slot regen's caller (``embed_regen``) still
    soft-fails it to None.
    """
    if not text or not text.strip():
        return None
    model = other_model or server._other_model_for_source(other_source)
    src = (other_source or "").lower()
    try:
        if "openai" in src:
            openai = getattr(svc, "openai", None)
            if openai is None:
                return None
            from vco_lib.embedding_service import _to_openai_api_model

            vec = openai.embed(_to_openai_api_model(model), text)
            return vec or None
        ollama = getattr(svc, "ollama", None)
        if ollama is None:
            return None
        vec = ollama.embed(model, text)
        return vec or None
    except Exception as exc:  # noqa: BLE001
        from vco_lib.embed_split import ChunkOverflowError
        from vco_lib.embedding_service import _is_context_overflow_error

        if _is_context_overflow_error(exc):
            raise ChunkOverflowError(model, len(text), str(exc)) from exc
        server.logger.debug(
            "_embed_text_in_other_model: embed in %s (%s) failed (%s)",
            other_source, model, exc,
        )
        return None

def _reset_rl_telemetry_writers() -> None:
    """Test/shutdown helper: drop all cached telemetry writers.

    v0.2.40 F2: the writer cache is per-process and per-(project, embedding)
    tuple. ``RLTelemetryWriter`` holds no persistent file handles or
    network sockets — its underlying ``RLDataLogger`` opens+closes the
    JSONL on every write via context manager — so clearing the dict is
    sufficient teardown. This helper exists so test fixtures can isolate
    state between tests and so any future shutdown hook has a single
    canonical reset path. Also clears the W3R-9 remembered project identity
    (in-process last-good + the fallback-warning latch) so tests can
    re-exercise the resolve-miss paths.
    """
    global _IDENTITY_FALLBACK_WARNED, _LAST_GOOD_BY_ROOT
    server._rl_telemetry_writers.clear()
    _LAST_GOOD_BY_ROOT.clear()
    _IDENTITY_FALLBACK_WARNED = False

def _rl_pack_linked_embs_for_node(
    node: dict,
    sibling_objs_by_source_id: dict[str, list],
    link_objs_by_title: dict[str, object],
    target_vector_name: str,
) -> tuple[list[list[float]], list[str]]:
    """Pack up to ``_RL_MAX_LINKED`` linked-slot vectors for one node.

    Order matches what ``claude_mcp_servers/rl_reranker/retrieval_rl.py::_train_rl_model``
    builds online today (lines 914-918):

        linked_raws = extra_chunks_of_same_node + actual_linked_nodes
        linked_type_idxs_final = [n_type_idx] * len(extra_chunks) + linked_type_idxs

    Offline replay reads this exact order from the v3 event and feeds it
    into ``_rl_model.update(..., linked_raws=...)`` with NO repacking.

    Args:
        node: The retrieval result dict for which we're building linked_embs.
            Must carry ``source_node_id`` (or fall through to title) and
            ``chunk_number`` so we can filter out the matched chunk itself
            from the sibling pool. ``links`` (a list of wikilink titles)
            drives the actual_linked_nodes side.
        sibling_objs_by_source_id: Pre-fetched Weaviate objects keyed by
            ``source_node_id``. Each value is a list of objects from the
            same KG row family. Vectors are pulled via
            ``_extract_obj_vector(obj, target_vector_name)``.
        link_objs_by_title: Pre-fetched Weaviate objects keyed by ``title``,
            one per linked-node title we resolved.
        target_vector_name: Active named-vector slot (e.g. "qwen3_embed")
            for ``_extract_obj_vector`` to look up.

    Returns:
        ``(packed_embs, packed_type_names)`` — both lists length
        ≤ ``_RL_MAX_LINKED``. ``packed_type_names`` carries the per-slot
        ``node_type`` string the container resolves to an int via
        ``self._rl_model.get_type_idx(name)`` (D1' invariant: type
        indices are process-local; ALWAYS ship names across the wire).
    """
    packed_embs: list[list[float]] = []
    packed_types: list[str] = []
    node_type = node.get("node_type") or "concept"

    # Step 1: extra chunks of THIS node (same source_node_id, different chunk_num).
    # `_format_obj` exports this field as `source_id` (already resolved from
    # `obj.properties.source_node_id` at format time, falling through to title
    # when the property is absent). Read `source_id` first; fall back to the
    # raw `source_node_id` property name for callers that pass un-formatted
    # node dicts (none today, but keep the helper schema-agnostic).
    source_id = node.get("source_id") or node.get("source_node_id") or node.get("title") or ""
    matched_chunk = node.get("chunk_number")
    if source_id:
        siblings = sibling_objs_by_source_id.get(source_id) or []
        # G3/near-chunk (2026-07-22): order the extra chunks of THIS node by
        # DISTANCE to the matched chunk so the immediate NEIGHBOURS (matched ± 1,
        # ± 2, …) fill the limited linked slots first. The three_chunks / full
        # detail tiers serve the matched chunk PLUS its neighbours as the scored
        # context; logging those neighbour embeddings (not arbitrary far-away
        # siblings) lets offline training reconstruct the exact window the model
        # saw. When ``matched_chunk`` is unknown, fall back to natural order.
        def _neighbour_key(sib):
            try:
                cn = sib.properties.get("chunk_num")
            except (AttributeError, KeyError):
                cn = None
            if matched_chunk is None or cn is None:
                return (1, 0)  # unknown distance sorts after known neighbours
            try:
                return (0, abs(int(cn) - int(matched_chunk)))
            except (TypeError, ValueError):
                return (1, 0)

        ordered_siblings = sorted(siblings, key=_neighbour_key)
        for sib in ordered_siblings:
            try:
                sib_chunk = sib.properties.get("chunk_num")
            except (AttributeError, KeyError):
                continue
            if sib_chunk == matched_chunk:
                continue  # the matched chunk itself; that's n_emb, not a linked slot
            vec = server._extract_obj_vector(sib, target_vector_name)
            if not vec:
                continue
            packed_embs.append(vec)
            packed_types.append(node_type)  # extra chunks share THIS node's type
            if len(packed_embs) >= server._RL_MAX_LINKED:
                return packed_embs, packed_types

    # Step 2: actual linked nodes (one vector per resolved link title).
    raw_links = node.get("links") or []
    for raw in raw_links:
        if len(packed_embs) >= server._RL_MAX_LINKED:
            break
        link_str = raw if isinstance(raw, str) else str(raw)
        # Strip wikilink decorations the typed-link parser may have left:
        # "uses::Tool" -> "Tool"; "[[Tool]]" -> "Tool".
        if "::" in link_str:
            link_str = link_str.split("::", 1)[1]
        link_str = link_str.strip().strip("[").strip("]")
        if not link_str:
            continue
        obj = link_objs_by_title.get(link_str)
        if obj is None:
            continue
        vec = server._extract_obj_vector(obj, target_vector_name)
        if not vec:
            continue
        packed_embs.append(vec)
        # Per-link node_type from the fetched object's properties; "concept" fallback.
        # `obj` is an untyped Weaviate v4 object (list element is inferred as
        # `object`); the `hasattr` guard + except make the `.properties` access
        # runtime-safe. pyright can't see through the dynamic client type.
        try:
            ltype = (obj.properties.get("node_type") or "concept") if hasattr(obj, "properties") else "concept"  # pyright: ignore[reportAttributeAccessIssue]
        except (AttributeError, KeyError):
            ltype = "concept"
        packed_types.append(str(ltype))

    return packed_embs, packed_types

def _rl_regenerate_node_vector(text: str, model_name: str) -> "list[float] | None":
    """F-G (v0.2.70, CORRECTED): regenerate a node's embedding from its TEXT.

    Thin shim to the shared ``rl_client.embed_regen.regenerate_node_vector`` so
    the MCP enrich path AND the hook enrich path share ONE copy of this logic
    (modularity ruling). Passes the MCP's cached EmbeddingService so the
    regenerated vector lives in the active model's space (F-D invariant). See
    that module for the full rationale.
    """
    from claude_mcp_servers.rl_client.embed_regen import regenerate_node_vector
    return regenerate_node_vector(
        text, model_name, embedding_service=server._get_embedding_service()
    )

def _rl_refetch_node_vector(
    node: dict,
    sibling_objs_by_source_id: dict[str, list],
    link_objs_by_title: dict[str, object],
    target_vector_name: str,
    *,
    model_name: str = "",
    allow_regen: bool = True,
) -> "list[float] | None":
    """F-G (v0.2.70): recover a node's own active-slot vector for citation cosine.

    Used by ``_rl_enrich_nodes_with_linked_embs`` ONLY when the node has no
    ``emb`` already attached (the dominant ~96%-absent case: hook-path nodes
    that never ran search-time emb enrichment, and collapse-survivors whose
    winning chunk was keyword-only / an adjacent chunk). Pulls a representative
    chunk's vector from the SAME ``include_vector=True`` fetch_objects the
    enrich pass already issued — no extra Weaviate roundtrip.

    Selection order (deterministic):
      1. The sibling under the node's source_id whose ``chunk_num`` equals the
         node's matched ``chunk_number`` (the exact matched chunk = the truest
         n_emb). Single-chunk nodes (chunk_num=1, total_chunks=1) match here.
      2. Any first sibling under the source_id with a non-empty active-slot
         vector (covers legacy ``chunk_num=0``/absent storage — the maintainer's
         single-chunk-bookkeeping concern: treat absent/0/1 as a valid node,
         never skip).
      3. The title-keyed link object's vector (last resort, when the
         source_id index missed but the title fetch hit).
      4. F-G CORRECTED: REGENERATE the vector from the node's chunk TEXT (the
         fetched object's ``content``) using the active model, so cosine is
         ALWAYS computable for a node whose text we have. Only when this also
         fails (no text / embed service down) does the caller drop the node.
         GATED by ``allow_regen`` (v0.2.73): the caller sets it False when the
         active slot is absent across the whole group, so this synchronous
         local model server embed is skipped rather than fired per-node (retrieval-lock
         guard — see ``_rl_enrich_nodes_with_linked_embs``' slot-presence probe).

    Pulls ONLY ``target_vector_name`` via ``_extract_obj_vector`` so a recovered
    vector can never come from a foreign embedding space (F-D invariant).
    Returns the vector list, or None when no comparable vector exists.
    """
    source_id = (
        node.get("source_id")
        or node.get("source_node_id")
        or node.get("title")
        or ""
    )
    matched_chunk = node.get("chunk_number")
    siblings = sibling_objs_by_source_id.get(source_id) or [] if source_id else []

    # 1. Exact matched chunk.
    if matched_chunk is not None:
        for sib in siblings:
            try:
                if sib.properties.get("chunk_num") == matched_chunk:
                    vec = server._extract_obj_vector(sib, target_vector_name)
                    if vec:
                        return vec
            except (AttributeError, KeyError, TypeError):
                continue

    # 2. Any sibling with a vector (covers absent/0 chunk_num — single-chunk
    #    nodes must be non-blocking; never gate on chunk metadata being >1).
    for sib in siblings:
        vec = server._extract_obj_vector(sib, target_vector_name)
        if vec:
            return vec

    # 3. Title-keyed link object fallback.
    title = node.get("title") or ""
    if title:
        link_obj = link_objs_by_title.get(str(title))
        if link_obj is not None:
            vec = server._extract_obj_vector(link_obj, target_vector_name)
            if vec:
                return vec

    # 4. F-G CORRECTED — regenerate from text so cosine is ALWAYS computable.
    # Prefer the fetched object's full ``content`` (matches the stored chunk
    # text), preferring the matched chunk; fall back to the node dict's content.
    #
    # v0.2.73 retrieval-lock guard: this step runs a SYNCHRONOUS Ollama embed
    # (blocking, on the retrieval coroutine). The caller passes
    # ``allow_regen=False`` when it has already determined the active slot is
    # absent on EVERY object in this group — in that state this would fire once
    # per node (up to limit*2 blocking embeds) and produce a citation vector
    # against a slot-mismatched collection that can't be trusted anyway. Skip
    # the regen; the node simply carries no comparable vector (same outcome as
    # a node fetched without include_vector).
    if not allow_regen:
        return None
    regen_text = ""
    for sib in siblings:
        try:
            if matched_chunk is not None and sib.properties.get("chunk_num") == matched_chunk:
                regen_text = sib.properties.get("content") or ""
                if regen_text:
                    break
        except (AttributeError, KeyError, TypeError):
            continue
    if not regen_text:
        for sib in siblings:
            try:
                regen_text = sib.properties.get("content") or ""
            except (AttributeError, KeyError, TypeError):
                regen_text = ""
            if regen_text:
                break
    if not regen_text and title:
        link_obj = link_objs_by_title.get(str(title))
        if link_obj is not None:
            try:
                # link_obj is an untyped Weaviate v4 object; the try/except makes
                # the dynamic `.properties` access runtime-safe (pyright infers
                # the dict value as `object`).
                regen_text = link_obj.properties.get("content") or ""  # pyright: ignore[reportAttributeAccessIssue]
            except (AttributeError, KeyError, TypeError):
                regen_text = ""
    if not regen_text:
        regen_text = node.get("content") or ""
    if regen_text and model_name:
        regen = server._rl_regenerate_node_vector(regen_text, model_name)
        if regen:
            server.logger.info(
                "RL refetch: regenerated embedding from text for node %r "
                "(stored vector unavailable)",
                (title or source_id)[:60],
            )
            return regen
    return None

def _rl_find_representative_obj(
    node: dict,
    sibling_objs_by_source_id: dict[str, list],
    link_objs_by_title: dict[str, object],
):
    """Return the representative Weaviate object for a node (v0.2.71 Sweep-C).

    Same deterministic selection order ``_rl_refetch_node_vector`` uses to pick a
    vector, but returns the OBJECT itself so the dual-log path can (a) pull the
    OTHER slot's vector off it via ``_extract_obj_vector(obj, other_slot)`` and
    (b) read its UUID + ``content`` for an on-the-fly other-slot backfill — all
    from the SAME ``include_vector=True`` fetch the enrich pass already issued
    (no second Weaviate query, case-(a) 1:1 fan-out). Returns None when no
    representative object is indexed for the node.
    """
    source_id = (
        node.get("source_id")
        or node.get("source_node_id")
        or node.get("title")
        or ""
    )
    matched_chunk = node.get("chunk_number")
    siblings = sibling_objs_by_source_id.get(source_id) or [] if source_id else []

    # 1. Exact matched chunk (the truest representative).
    if matched_chunk is not None:
        for sib in siblings:
            try:
                if sib.properties.get("chunk_num") == matched_chunk:
                    return sib
            except (AttributeError, KeyError, TypeError):
                continue
    # 2. Any first sibling under the source_id.
    if siblings:
        return siblings[0]
    # 3. Title-keyed link object fallback.
    title = node.get("title") or ""
    if title:
        link_obj = link_objs_by_title.get(str(title))
        if link_obj is not None:
            return link_obj
    return None

# ── Per-slot truncation state off STORED chunk rows (v0.2.92, m-R6-1) ──────
#
# The KG dual-write persists the per-call truncation record as TWO chunk
# properties, BOTH derived from the ONE atomic capture
# (``EmbeddingService.embed_text_all_configured_tagged`` — the complete
# per-call record — see the store site in ``server.store_knowledge_node``):
#
#   * ``truncated_slots`` (v0.2.92) — the COMPLETE record: every configured
#     slot, the ACTIVE one included, whose stored vector was embedded from a
#     bounded leading sub-window. Its PRESENCE is the era marker: only rows
#     written after it landed can answer for the ACTIVE slot.
#   * ``secondary_truncated_slots`` (R3-2) — the SECONDARY-only view, kept
#     byte-for-byte for back-compat. It records no active-slot state EVER:
#     whether the read-time ACTIVE slot was a secondary at write time is not
#     recorded, so this property CANNOT answer for the active slot. Asking
#     ``active_slot in secondary_truncated_slots`` of an old row yields False
#     — a confident wrong answer, exactly the coercion
#     ``rl_logger.resolve_emb_truncation_state`` exists to prevent.

#: COMPLETE per-slot truncation record; presence marks a row that can answer
#: for EVERY slot (the ACTIVE slot included).
#: W3: defined ONCE in ``vco_lib.kg_truncation_tags`` (the writer-side home)
#: and imported above — every writer and reader shares this one definition.
#: R3-2 property: SECONDARY slots only. Never answers for the ACTIVE slot
#: (``SECONDARY_TRUNCATED_SLOTS_PROP``, same import).


def _stored_slot_truncation_state(
    rep_obj,
    slot: str,
    *,
    legacy_property_covers_slot: bool,
) -> "bool | None":
    """ONE reader: was ``slot``'s stored vector a bounded leading window?

    Used by BOTH truncation legs — the dual-log OTHER slot (v4) and the
    ACTIVE slot (v0.2.92 m-R6-1) — so the membership rule cannot drift
    between two separate expressions. Returns a tri-state:

      * ``True`` / ``False`` — the row positively knows the answer for
        ``slot`` (an explicit ``False`` is a real full-fidelity answer);
      * ``None`` — UNKNOWN. The caller must leave the state UNSET so the
        event resolves ``TRUNCATION_UNKNOWN`` downstream — never a guessed
        False (see ``rl_logger.resolve_emb_truncation_state``).

    Resolution order:
      1. ``truncated_slots`` (v0.2.92+ rows), scoped by
         ``truncation_measured_slots``: a real answer for every slot the
         writer MEASURED — the ACTIVE one included. A slot the row does NOT
         list as measured is UNKNOWN, not False: that is the case of a
         single-slot backfill adding a vector the original full write never
         looked at, whose absence from the truncated list would otherwise
         read as a confident full-fidelity claim.
      2. ``secondary_truncated_slots`` (pre-v0.2.92 rows): answers only for
         slots that property covers, which the caller asserts via
         ``legacy_property_covers_slot``. The dual-log OTHER slot passes
         True (that property was written for exactly those slots, so an
         unlisted slot on a row that HAS the property is full-fidelity).
         The ACTIVE slot passes False: an old row records nothing about
         its active-at-write-time slot, so the honest answer is UNKNOWN —
         even when the read-time active slot happens to appear in the
         legacy list, that coincidence is not a recorded fact.

    Rows carrying NEITHER property (pre-R3-2) are UNKNOWN for every slot.
    Soft-fail: a missing/odd-shaped ``rep_obj`` or property container is
    UNKNOWN, never an exception.
    """
    try:
        props = rep_obj.properties or {}
    except (AttributeError, TypeError):
        return None
    if not isinstance(props, dict):
        return None
    complete = props.get(TRUNCATED_SLOTS_PROP)
    if isinstance(complete, (list, tuple)):
        measured = props.get(MEASURED_SLOTS_PROP)
        if isinstance(measured, (list, tuple)) and slot not in measured:
            return None  # never measured on this row → UNKNOWN, not False
        return slot in complete
    if not legacy_property_covers_slot:
        return None
    legacy = props.get(SECONDARY_TRUNCATED_SLOTS_PROP)
    if isinstance(legacy, (list, tuple)):
        return slot in legacy
    return None


def _rl_attach_active_truncation_for_node(
    node: dict,
    rep_obj,
    active_slot: str,
) -> None:
    """Attach the ACTIVE slot's persisted truncation state (v0.2.92 m-R6-1).

    The SECONDARY slots' truncation state has reached the RL event since
    schema v4 (``emb_other_truncated`` → the dual-log second event's
    ``emb_truncated``); the ACTIVE slot's equivalent — set at the embed site
    when the runner refused the full text — had NO reader: a WARNING log was
    its only consumer. Under the user's priority ordering (P1 retrieval
    correctness > P2 main-embedder telemetry > P3 secondary telemetry) that
    was inverted, so the active state is now PERSISTED like the secondary's
    (the ``truncated_slots`` chunk property) and carried on the MAIN
    retrieval event's per-node ``emb_truncated``.

    Reads the node's representative chunk row through the ONE shared reader
    (``_stored_slot_truncation_state`` — the same helper the other-slot leg
    uses) with ``legacy_property_covers_slot=False``: a row written before
    ``truncated_slots`` existed cannot answer for the active slot, so the
    state stays UNSET → ``TRUNCATION_UNKNOWN`` downstream, never a False
    coerced out of ``secondary_truncated_slots``.

    Fidelity note, stated because a looser claim would be wrong: the state
    describes the chunk row ``_rl_find_representative_obj`` selects (the
    matched chunk, first sibling, or title-keyed link object — the same
    deterministic selection ``_rl_refetch_node_vector`` uses to pick a
    vector). For a node whose active vector was REGENERATED at retrieval
    time (the refetch path's step-4 regen) the fresh embed's verdict is not
    persisted anywhere yet; the stored-row state is the best available
    answer and is used as-is.
    """
    if rep_obj is None or not active_slot:
        return
    state = _stored_slot_truncation_state(
        rep_obj, active_slot, legacy_property_covers_slot=False
    )
    if state is not None:
        node["emb_truncated"] = state


def _rl_attach_other_slot_for_node(
    node: dict,
    rep_obj,
    *,
    other_slot: str,
    other_query_emb: "list[float] | None",
    other_model_name: str,
    backfill_other: bool,
    coll_for_backfill=None,
) -> None:
    """Attach ``emb_other`` / ``cos_qn_other`` to one node (v0.2.71 Sweep-C).

    Pulls the OTHER slot's vector off the already-fetched representative object.
    When the other slot is genuinely empty (node embedded BEFORE dual-write was
    enabled) AND ``backfill_other`` is on, generates it on-the-fly via the shared
    ``ensure_slot_embedding`` (model-aware chunking keyed on ``other_model_name``,
    async store-back) — the lazy "fill it" that replaces the "skip it" path. When
    backfill is off, a missing other slot leaves the node without ``emb_other``
    (the second event then drops it). Soft-fail throughout.

    v4 (2026-09-04): a STORAGE-read vector additionally attaches
    ``emb_other_truncated`` (bool) read through the ONE shared reader
    ``_stored_slot_truncation_state`` (the same helper the ACTIVE-slot leg
    uses): from the chunk's ``truncated_slots`` record on v0.2.92+ rows, else
    from the legacy ``secondary_truncated_slots`` property, so the dual-log
    second event can identify truncated secondary vectors from the EVENT
    ALONE. A backfilled vector leaves the state unset (unknown) — see the
    inline note at the ``from_storage`` assignment.
    """
    if rep_obj is None or not other_slot:
        return
    emb_other = server._extract_obj_vector(rep_obj, other_slot)
    # v4 (2026-09-04): a vector read from STORAGE has a KNOWABLE truncation
    # state — the KG write persisted it as the chunk's
    # ``secondary_truncated_slots`` property (R3-2). A vector generated by
    # the backfill below does NOT (the backfill computes its leading-window
    # verdict and MERGES it into the STORED row's truncation record via the
    # shared merger — W3 — but THIS event still reflects the pre-patch row,
    # whose state was not recorded), so it stays unset → the event resolves
    # TRUNCATION_UNKNOWN, never a guessed False (see
    # rl_logger.resolve_emb_truncation_state).
    from_storage = bool(emb_other)
    if not emb_other and backfill_other and other_model_name:
        # Lazy on-use backfill: compute the OTHER slot's vector from the
        # representative object's stored content (full chunk) sized to the
        # OTHER model's preset, and schedule the store-back. The freshly
        # computed vector is used for THIS request immediately.
        try:
            uid = getattr(rep_obj, "uuid", None)
            content = ""
            try:
                content = rep_obj.properties.get("content") or ""
            except (AttributeError, KeyError, TypeError):
                content = ""
            if not content:
                content = node.get("content") or ""
            if content and uid is not None and coll_for_backfill is not None:
                from claude_mcp_servers.rl_client.embed_regen import (
                    ensure_slot_embedding,
                )

                svc = server._get_embedding_service()
                # Derive the short source tag from the slot so the other-model
                # embed routes to the right backend family (qwen3/arctic/openai).
                other_src = server._slot_short_source(other_slot)

                def _other_embed(sized_text: str):
                    return server._embed_text_in_other_model(
                        svc, sized_text, other_src, other_model_name
                    )

                emb_other = ensure_slot_embedding(
                    uid,
                    content,
                    other_slot,
                    other_model_name,
                    coll_for_backfill,
                    svc,
                    embed_fn=_other_embed,
                    # W3: hand the row's CURRENT properties to the store-back
                    # so the leading-window verdict merges into the stored
                    # truncation record (shared merger; None-safe — a row
                    # without a complete record stays UNKNOWN).
                    existing_props=(
                        rep_obj.properties
                        if isinstance(rep_obj.properties, dict)
                        else None
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            server.logger.debug(
                "dual-log: other-slot backfill failed for node %r (%s)",
                (node.get("title") or "")[:60], exc,
            )
    if not emb_other:
        return
    node["emb_other"] = emb_other
    # v4: attach the OTHER slot's truncation state when it came from storage
    # (see the from_storage note above). ``secondary_truncated_slots`` is the
    # list of slot names whose stored vector was embedded from a bounded
    # sub-window; a MISSING property (pre-R3-2 rows, single-slot schema)
    # leaves the state unset → TRUNCATION_UNKNOWN downstream.
    if from_storage:
        # ONE shared reader — the same helper the ACTIVE-slot leg uses
        # (v0.2.92 m-R6-1) — so the membership rule cannot drift between the
        # two legs. ``legacy_property_covers_slot=True``: the R3-2 property
        # was written for exactly these secondary slots, so an unlisted slot
        # on a row that HAS the property is a real full-fidelity answer
        # (behaviour identical to the pre-v0.2.92 inline membership check).
        state = _stored_slot_truncation_state(
            rep_obj, other_slot, legacy_property_covers_slot=True
        )
        if state is not None:
            node["emb_other_truncated"] = state
    if other_query_emb:
        try:
            node["cos_qn_other"] = server._cosine(other_query_emb, emb_other)
        except Exception:  # noqa: BLE001
            pass

# ── X-4 (v0.2.75): enrichment fan-out gate ─────────────────────────────
#
# ``_rl_enrich_nodes_with_linked_embs`` issues one batched Weaviate
# ``fetch_objects(include_vector=True)`` per collection on EVERY
# hybrid_search / semantic_graph_search / CLI kg-search, unconditionally.
# Those fetches hit WEAVIATE (not the RL container — an RL-down install
# makes them pointless, not failing), and their only consumers are:
#
#   * the RL rerank RPC (candidates carry ``n_emb`` into ``cache_nodes``,
#     and the citation ctx feeds the online ``/rl_update_v3``), and
#   * the retrieval/citation telemetry events.
#
# Free tier DELIBERATELY still emits telemetry (the historical corpus
# accumulates — see ``rerank_and_emit``'s tier-gate comment), so enrichment
# is NOT dead weight there: the predicate's consumer term keeps it running.
# The genuinely dead configuration is "no telemetry consumer AND rerank
# won't run" — e.g. fully opted-out free tier, or a licensed install whose
# cached negotiation verdict (RL-10 completion) hard-refuses the pairing.
#
# The verdict is TTL-cached per process (default 60 s, ``RL_ENRICH_GATE_TTL_S``)
# because its inputs (license probe, hub toggle, env gates, consent file) are
# comparatively expensive and change rarely; the TTL bounds the staleness
# window after a mid-session opt-in flip. FALL OPEN on any probe error —
# over-fetching is cheaper than silently starving a paying user's corpus.

_RL_ENRICH_GATE_TTL_ENV = "RL_ENRICH_GATE_TTL_S"
_RL_ENRICH_GATE_DEFAULT_TTL_S = 60.0
# (verdict, monotonic-ts) or None. Per-module-object cache — a pure memo,
# so the dual-import-path duplication documented in the module header is
# harmless (each path just memoises independently).
_rl_enrich_gate_cache: "tuple[bool, float] | None" = None


def _rl_enrich_gate_reset_for_test() -> None:
    """Test hook — drop the TTL-cached gate verdict."""
    global _rl_enrich_gate_cache
    _rl_enrich_gate_cache = None


def _rl_enrichment_consumer_exists() -> bool:
    """X-4: True iff SOMETHING consumes the enrichment fan-out's output.

    Term 1 — a retrieval-event consumer exists (local hub write or upload
    queue; free tier included). Term 2 — the rerank will actually run:
    ``_resolve_rl_enabled()`` (license tier + per-project toggle), REFINED by
    the RL-10 cached negotiation verdict — a licensed install whose every
    negotiated client pairing is a hard refuse will not rerank, so a
    rerank-only consumer is dead. Never raises; errors fall OPEN (True).
    """
    try:
        from claude_mcp_servers.rl_client.search_pipeline import (
            _retrieval_emit_has_consumer,
        )

        if _retrieval_emit_has_consumer():
            return True
    except Exception:  # noqa: BLE001 — fall open
        return True
    try:
        from claude_mcp_servers.rl_client.search_pipeline import _resolve_rl_enabled

        if not _resolve_rl_enabled():
            return False
    except Exception:  # noqa: BLE001 — fall open
        return True
    # Licensed + toggled on. Fold in the cached negotiation verdicts (task-1
    # memo on each RLClient instance): only when every KNOWN verdict is a
    # hard refuse is the rerank positively dead. No verdict yet / any
    # non-refusing verdict → fall open (the rerank may run).
    try:
        from claude_mcp_servers.rl_client.search_pipeline import (
            _NEGOTIATION_CACHE_ATTR,
            _NEGOTIATION_REFUSE_STATUSES,
        )

        instances = getattr(server, "_rl_client_instances", None) or {}
        verdicts = [
            getattr(c, _NEGOTIATION_CACHE_ATTR, None) for c in instances.values()
        ]
        known = [v for v in verdicts if v is not None]
        if known and all(
            getattr(v, "status", "") in _NEGOTIATION_REFUSE_STATUSES for v in known
        ):
            return False
    except Exception:  # noqa: BLE001 — the fold is best-effort
        pass
    return True


def _rl_enrichment_gate_open() -> bool:
    """X-4: TTL-cached wrapper over ``_rl_enrichment_consumer_exists``."""
    global _rl_enrich_gate_cache
    import time as _time

    from vco_lib.env_values import env_float  # noqa: PLC0415 — the one env-float reader

    ttl = env_float(_RL_ENRICH_GATE_TTL_ENV, _RL_ENRICH_GATE_DEFAULT_TTL_S)
    now = _time.monotonic()
    cached = _rl_enrich_gate_cache
    if cached is not None and (now - cached[1]) < ttl:
        return cached[0]
    try:
        verdict = bool(server._rl_enrichment_consumer_exists())
    except Exception:  # noqa: BLE001 — fall open
        verdict = True
    _rl_enrich_gate_cache = (verdict, now)
    return verdict


def _rl_enrich_nodes_with_linked_embs(
    nodes: list[dict],
    query_emb: "list[float] | None",
    active_slot: str,
    *,
    coll_resolver=None,
    model_name: str = "",
    other_slot: str = "",
    other_query_emb: "list[float] | None" = None,
    other_model_name: str = "",
    backfill_other: bool = False,
) -> None:
    """Attach v3 training fields to each node in-place.

    For every node (post-collapse, one entry per file):
      - ``n_emb``: best-chunk vector (the matched chunk; pulled from the
        node's existing ``emb`` field, which the search path already
        populated from Weaviate's returned object). Logging both ``emb``
        AND ``n_emb`` is redundant but cheap; offline_trainer prefers
        ``n_emb`` when both are present (v3 contract).
      - ``emb_truncated`` (v0.2.92 m-R6-1): the ACTIVE slot's persisted
        truncation state, read off the node's representative chunk row via
        the ONE shared reader ``_stored_slot_truncation_state``. Tri-state:
        True/False where the row's ``truncated_slots`` property can answer,
        ABSENT (→ ``TRUNCATION_UNKNOWN``) on rows that predate it — never a
        False coerced out of ``secondary_truncated_slots``, which records
        secondaries only.
      - ``linked_embs``: MAX_LINKED packed vectors built by
        ``_rl_pack_linked_embs_for_node`` (extras_of_this_node + actual_links,
        truncated).
      - ``linked_type_names``: parallel array of per-slot node_type strings.
      - ``cos_qn``: max cos(query_emb, n_emb). Already present in many
        cases (set by the search path's per-result enrichment block at
        server.py:4179-4185); recomputed here only when missing.
      - ``cos_ql``: mean cos(query_emb, link_i) over linked_embs.
        Pre-computed scalar so offline replay matches online byte-identically
        without re-fetching link embeddings (the locked design from the
        2026-06-04 spec).
      - ``cos_nl``: mean cos(n_emb, link_i) over linked_embs. Same rationale.

    ONE batched Weaviate ``fetch_objects`` per collection (grouped by the
    ``collection`` field on each node dict) does the heavy lifting:

        Filter.by_property("source_node_id").contains_any([all source ids])
        | Filter.by_property("title").contains_any([all link titles])
        + include_vector=True

    Soft-fail: if Weaviate is unreachable or the fetch raises, the node
    keeps whatever fields were already set (typically just ``emb`` +
    ``cos_qn``); ``linked_embs`` stays absent and the v3 event ships a
    truncated payload. The offline trainer defaults missing ``linked_embs``
    to ``[]`` and the gradient step degenerates to "no linked-slot input"
    — same as a node with no actual links would produce.

    Args:
        nodes: Mutable list of per-node dicts (post-collapse). Modified
            in place — function returns None.
        query_emb: Active-slot query vector. When None, ``cos_qn`` /
            ``cos_ql`` are not computed.
        active_slot: Named-vector slot to pull from Weaviate objects
            (e.g. ``"qwen3_embed"``).
        coll_resolver: Optional callable ``(collection_name) -> coll
            handle`` for testing. Defaults to ``get_weaviate_client()
            .collections.get(name)``.
        other_slot: v0.2.71 Sweep-C dual-log — the OTHER embedding slot
            (e.g. ``"qwen3_embed"`` on an arctic-active install). When set,
            each node also gets ``emb_other`` (the OTHER slot's per-node
            vector pulled from the SAME already-fetched objects — no second
            Weaviate query, case-(a) 1:1 fan-out) and ``cos_qn_other``
            (cos(other_query_emb, emb_other)). v0.2.106 additionally packs
            ``linked_embs_other`` / ``linked_type_names_other`` (the OTHER
            slot's linked-slot vectors, same packer + caps as ``linked_embs``)
            so the dual-log twin can carry its own linked context (survey
            G1). Empty → no dual-log enrichment.
        other_query_emb: The query vector in the OTHER slot's space, used to
            compute ``cos_qn_other``. Required for ``cos_qn_other``; absent →
            ``emb_other`` may still be attached, ``cos_qn_other`` is skipped.
        other_model_name: Model id for the OTHER slot (drives the chunk preset
            for the on-the-fly backfill). Only consulted when ``backfill_other``.
        backfill_other: When True AND a node's other slot is genuinely empty
            (node embedded BEFORE dual-write was enabled), compute the OTHER
            slot's vector on-the-fly via ``ensure_slot_embedding`` (model-aware
            chunking) and store it back async. Gated by the caller to dual-write
            installs only — the lazy "fill it" that replaces the "skip it" path.
            False → a missing other slot is simply skipped (node has no
            ``emb_other`` and is dropped from the second event).
    """
    if not nodes:
        return

    # X-4 (v0.2.75): skip the whole fan-out when nothing consumes it — see
    # the gate block above. Routed through ``server.`` so tests can patch it.
    try:
        if not server._rl_enrichment_gate_open():
            server.logger.debug(
                "RL enrich: no consumer (rerank gated off + no telemetry "
                "consumer); skipping enrichment fan-out"
            )
            return
    except Exception:  # noqa: BLE001 — gate errors fall open to enrich
        pass

    # Group nodes by collection so we can issue ONE fetch per collection.
    by_collection: dict[str, list[dict]] = {}
    for n in nodes:
        if not isinstance(n, dict):
            continue
        c = str(n.get("collection") or "")
        if not c:
            continue
        by_collection.setdefault(c, []).append(n)

    if not by_collection:
        return

    if coll_resolver is None:
        try:
            client = server.get_weaviate_client()
        except Exception as exc:
            server.logger.debug("RL enrich: get_weaviate_client failed (%s); skipping", exc)
            return

        # Named distinctly (not `def coll_resolver`) so the local fallback does
        # not shadow the parameter of the same name — a `def` rebinding a param
        # trips pyright's reportRedeclaration. Assign the callable instead.
        def _default_coll_resolver(name: str):
            return client.collections.get(name)

        coll_resolver = _default_coll_resolver

    # The filter builder of the live host (v0.2.102 W6-M): weaviate-client's
    # ``Filter`` inside the MCP, the plain-HTTP adapter's in the hook producer
    # (whose collection handles come from ``kg_http``) — never a weaviate
    # import on the hook path.
    try:
        Filter = server.Filter
    except Exception as exc:
        server.logger.debug("RL enrich: Filter import failed (%s); skipping", exc)
        return

    for collection_name, group_nodes in by_collection.items():
        # Skip collections whose schema doesn't match the KG row shape this
        # helper expects. The Code* family (CodeFunction / CodeClass / CodeAPI /
        # CodeInteraction / CodeModule) has no `source_node_id`, no `links`,
        # and (per `_format_obj`'s "Untitled" default) all rows would group
        # under a single bogus source_id — every per-call enrichment would
        # then crash inside fetch_objects (caught by the per-group try/except
        # below but logging debug-level noise on every search). Pre-filtering
        # here is cleaner. See KG node concepts/code-graph-schema for the
        # canonical schema reference.
        if collection_name.startswith("Code"):
            continue

        # Collect identifiers we'll need from Weaviate.
        # Read `source_id` (the `_format_obj` output field name; resolved at
        # format time from `obj.properties.source_node_id` with title fallback)
        # first; fall back to raw `source_node_id` for callers that pass
        # un-formatted node dicts.
        source_ids: list[str] = []
        link_titles: list[str] = []
        for n in group_nodes:
            sid = n.get("source_id") or n.get("source_node_id") or n.get("title")
            if sid:
                source_ids.append(str(sid))
            for raw in n.get("links") or []:
                link_str = raw if isinstance(raw, str) else str(raw)
                if "::" in link_str:
                    link_str = link_str.split("::", 1)[1]
                link_str = link_str.strip().strip("[").strip("]")
                if link_str:
                    link_titles.append(link_str)

        # Dedup before sending across the wire (Weaviate accepts repeats but
        # the in-process post-filter dicts only key by unique strings).
        unique_source_ids = list({s for s in source_ids if s})
        unique_link_titles = list({t for t in link_titles if t})

        if not unique_source_ids and not unique_link_titles:
            continue

        # Build filter: source_node_id in [...] OR title in [...].
        try:
            filt = None
            if unique_source_ids:
                filt = Filter.by_property("source_node_id").contains_any(unique_source_ids)
            if unique_link_titles:
                title_filt = Filter.by_property("title").contains_any(unique_link_titles)
                filt = title_filt if filt is None else (filt | title_filt)
        except Exception as exc:
            server.logger.debug("RL enrich: filter build failed (%s); skipping group", exc)
            continue

        # ONE Weaviate roundtrip for this collection. Generous limit upper-bound:
        # MAX_LINKED chunks per node + actual links per node, both capped.
        max_rows = len(group_nodes) * (server._RL_MAX_LINKED * 2 + 8)
        try:
            coll = coll_resolver(collection_name)
            resp = coll.query.fetch_objects(
                filters=filt,
                include_vector=True,
                limit=max_rows,
            )
            fetched = list(resp.objects)
        except Exception as exc:
            server.logger.debug(
                "RL enrich: fetch_objects on %s failed (%s); skipping group",
                collection_name, exc,
            )
            continue

        # Index by source_node_id (for sibling chunks) and by title (for actual links).
        sibling_objs_by_source_id: dict[str, list] = {}
        link_objs_by_title: dict[str, object] = {}
        for obj in fetched:
            try:
                props = obj.properties
            except AttributeError:
                continue
            sid = props.get("source_node_id")
            if sid:
                sibling_objs_by_source_id.setdefault(str(sid), []).append(obj)
            title = props.get("title")
            if title:
                # title -> single object; if multiple chunks of the same title
                # land in the result, the highest-chunk-num one wins (arbitrary
                # but deterministic). For linked-node embeddings the chunk
                # choice is asymmetric — we want ONE representative emb per
                # linked node.
                existing = link_objs_by_title.get(str(title))
                if existing is None:
                    link_objs_by_title[str(title)] = obj
                else:
                    try:
                        if (props.get("chunk_num") or 0) < (
                            getattr(existing, "properties", {}).get("chunk_num") or 0
                        ):
                            continue
                        link_objs_by_title[str(title)] = obj
                    except (AttributeError, TypeError):
                        pass

        # SLOT-PRESENCE PROBE (v0.2.73 retrieval-lock fix): does ANY fetched
        # object in this group actually carry the active named-vector slot?
        # When the collection was embedded under a different/renamed slot (or
        # predates the active slot), _extract_obj_vector returns None for every
        # object (F-D: never fall back to a foreign slot). In that state the
        # per-node step-4 fallback in _rl_refetch_node_vector would fire a
        # SYNCHRONOUS Ollama re-embed for EVERY node — up to `limit*2` blocking
        # embeds serialized on the retrieval coroutine = the "lock on retrieval"
        # the maintainer hit. Detect it ONCE here and disable the per-node
        # text-regen for this group (steps 1-3 already can't find a vector, so
        # step 4 is the only thing that would run, and re-embedding against a
        # slot-mismatched collection yields a citation vector that can't be
        # trusted anyway). One WARN instead of N blocking embeds.
        slot_present_in_group = any(
            server._extract_obj_vector(obj, active_slot) is not None
            for obj in fetched
        )
        if fetched and not slot_present_in_group:
            server.logger.warning(
                "RL enrich: active slot %r absent on all %d fetched objects in "
                "%s — skipping per-node text-regen (would block the retrieval "
                "on %d synchronous embeds). Collection likely embedded under a "
                "different slot / predates the active model; re-analyze to "
                "backfill.",
                active_slot, len(fetched), collection_name, len(group_nodes),
            )

        # Per-node enrichment.
        for n in group_nodes:
            packed_embs, packed_types = server._rl_pack_linked_embs_for_node(
                n,
                sibling_objs_by_source_id,
                link_objs_by_title,
                active_slot,
            )
            n["linked_embs"] = packed_embs
            n["linked_type_names"] = packed_types

            # v0.2.106 (training-readiness survey G1, 2026-11-11): pack the
            # OTHER slot's linked vectors from the SAME already-fetched
            # objects — the one packer call is the shape/caps contract, so
            # the twin's linked slots are neighbour-first ordered and
            # _RL_MAX_LINKED capped exactly like the active event's. Pre-106
            # dual-log twins shipped with the linked fields stripped
            # (search_pipeline._ACTIVE_SPACE_ONLY_FIELDS), so the other
            # slot's net trained with 5 zeroed linked slots while an
            # other-slot-ACTIVE install would have filled them (train/serve
            # skew). A linked row lacking the other-slot vector is skipped
            # by the packer — never fabricated — so a twin node may carry
            # fewer slots than the active record; the trainer zero-pads.
            if other_slot:
                try:
                    packed_other, types_other = server._rl_pack_linked_embs_for_node(
                        n,
                        sibling_objs_by_source_id,
                        link_objs_by_title,
                        other_slot,
                    )
                    n["linked_embs_other"] = packed_other
                    n["linked_type_names_other"] = types_other
                except Exception as exc:  # noqa: BLE001 — enrich never breaks search
                    server.logger.debug(
                        "dual-log: other-slot linked pack failed for %r (%s)",
                        (n.get("title") or "")[:60], exc,
                    )

            # n_emb: prefer the existing emb (already on the dict from search).
            n_emb = n.get("emb")

            # F-G (v0.2.70): when `emb` is absent — the dominant case on the
            # hook path (rl_kg_search.py never runs the search-time emb
            # enrichment) and on any node whose collapse-winning chunk was a
            # keyword-only / adjacent chunk — RE-PULL the matched node's own
            # active-slot vector from THIS collection's already-fetched objects
            # (the same include_vector=True fetch_objects above that built the
            # sibling/link indices). Deep-bugsweep BUG #2 measured n_emb absent
            # on ~96% of retrievals, which makes cosine citations structurally
            # impossible no matter how the lifecycle (F-A/B) is fixed. Pulling
            # the vector here, at citation-cache populate time, closes that gap
            # without an extra Weaviate roundtrip.
            #
            # Match a representative chunk for the node: prefer the matched
            # chunk_number, else the first sibling under the node's source_id,
            # else (no source_id index hit) the title-keyed link object. The
            # vector comes from the SAME active_slot the answer will be embedded
            # with — never a foreign slot (F-D invariant via _extract_obj_vector).
            if not n_emb:
                refetched = server._rl_refetch_node_vector(
                    n, sibling_objs_by_source_id, link_objs_by_title, active_slot,
                    model_name=model_name or server.EMBEDDING_MODEL,
                    # Only allow the step-4 synchronous text-regen when the slot
                    # is actually present somewhere in this group. If it's absent
                    # everywhere, steps 1-3 can't succeed for ANY node and step 4
                    # would block the retrieval on N Ollama embeds (see the
                    # slot-presence probe above). Steps 1-3 still run (cheap,
                    # no-op here) so a stray per-node hit is still recovered.
                    allow_regen=slot_present_in_group,
                )
                if refetched:
                    n_emb = refetched
                    n["emb"] = refetched  # mirror so _build_log_nodes carries it

            if n_emb:
                n["n_emb"] = n_emb

            # v0.2.92 (m-R6-1): ONE representative chunk object per node,
            # shared by BOTH truncation-state legs — the ACTIVE slot's state
            # attached just below and the dual-log other-slot attach further
            # down. Same deterministic selection the vector refetch uses
            # (matched chunk, first sibling, title-keyed fallback), so the
            # state is read off the same row the representative vector comes
            # from. Soft-fail: no representative → state stays unset →
            # TRUNCATION_UNKNOWN downstream.
            try:
                _rep_obj = server._rl_find_representative_obj(
                    n, sibling_objs_by_source_id, link_objs_by_title
                )
            except Exception:  # noqa: BLE001 — selection is best-effort
                _rep_obj = None
            # The ACTIVE slot's persisted truncation state → the MAIN event's
            # per-node ``emb_truncated`` (set only when the stored row can
            # answer, i.e. it carries ``truncated_slots``).
            if n_emb:
                server._rl_attach_active_truncation_for_node(
                    n, _rep_obj, active_slot
                )

            # cos_qn (re-)compute when we have both inputs.
            if query_emb and n_emb and "cos_qn" not in n:
                try:
                    n["cos_qn"] = server._cosine(query_emb, n_emb)
                except Exception:
                    pass

            # cos_ql = mean cos(query, link_i)
            if query_emb and packed_embs:
                try:
                    cosines = [server._cosine(query_emb, e) for e in packed_embs]
                    n["cos_ql"] = sum(cosines) / max(len(cosines), 1)
                except Exception:
                    pass

            # cos_nl = mean cos(n_emb, link_i)
            if n_emb and packed_embs:
                try:
                    cosines = [server._cosine(n_emb, e) for e in packed_embs]
                    n["cos_nl"] = sum(cosines) / max(len(cosines), 1)
                except Exception:
                    pass

            # v0.2.71 Sweep-C dual-log: attach the OTHER slot's per-node vector
            # (emb_other / cos_qn_other) from the SAME already-fetched objects.
            # Case-(a) 1:1 fan-out — no second Weaviate query. When the other
            # slot is empty AND backfill is on (dual-write install), generate it
            # on-the-fly + store back (lazy fill replacing skip). Soft-fail.
            if other_slot:
                try:
                    server._rl_attach_other_slot_for_node(
                        n,
                        _rep_obj,
                        other_slot=other_slot,
                        other_query_emb=other_query_emb,
                        other_model_name=other_model_name,
                        backfill_other=backfill_other,
                        coll_for_backfill=coll,
                    )
                except Exception as exc:  # noqa: BLE001
                    server.logger.debug(
                        "dual-log: other-slot enrich failed for node %r (%s)",
                        (n.get("title") or "")[:60], exc,
                    )

def _resolve_dual_rl_log_enabled() -> bool:
    """Whether dual-RL-log fan-out is on for this process (v0.2.71 Sweep-C).

    HARD precondition: dual-log only makes sense when dual-WRITE is on, because
    the second event needs the OTHER slot's per-node vectors which ONLY exist
    when ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` populated them (or the lazy backfill
    fills them). So this returns True iff BOTH:

      1. ``DUAL_RL_LOG_ENABLED`` env is truthy, AND
      2. ``_resolve_write_all_slots()`` (the dual-WRITE gate) is True.

    If dual-log is requested but dual-write is OFF, this returns False (forced
    off) — the second event is never emitted (see the tests). The value this
    reads arrives via the launcher.db → ProjectConfig → settings.json env
    projection (v0.2.71 T-B-flags; ``vco_lib/config_projection.py``
    ``APP_STATE_KEY_DUAL_RL_LOG_DEFAULT`` per-project override, global
    ``embedding.dual_rl_log_default`` fallback, pinned by
    ``tests/test_dual_flags_projection.py``) — this env read IS the projected
    channel; there is deliberately no launcher.db read here (the projection
    runs at project-open time, so a mid-session DB change reaches the next
    session's env, not this process).
    """
    raw = os.environ.get(server.DUAL_RL_LOG_ENABLED_ENV, "").strip().lower()
    if raw not in ("1", "true", "yes", "on"):
        return False
    try:
        from vco_lib.embedding_service import _resolve_write_all_slots

        if not _resolve_write_all_slots():
            server.logger.debug(
                "dual-log requested but dual-write (DUAL_EMBEDDING_WRITE_ALL_SLOTS) "
                "is OFF; forcing dual-log off (the other slot's vectors won't exist)"
            )
            return False
    except Exception as exc:  # noqa: BLE001
        server.logger.debug("_resolve_dual_rl_log_enabled: write-gate probe raised (%s)", exc)
        return False
    return True

async def _resolve_dual_rl_log_inputs(
    query: str,
    active_slot: str,
    *,
    embed_budget_s: "float | None" = None,
    task_type: str = "",
    query_task: "str | None" = None,
) -> "dict | None":
    """Resolve the OTHER-slot inputs for the dual-log fan-out (v0.2.71 Sweep-C).

    Returns a dict ``{other_slot, other_source, other_dim, other_model,
    other_query_emb}`` when dual-log is on AND a single distinct OTHER text slot
    is resolvable, else None (caller does the bare single-log path). The OTHER
    slot is whatever ``embed_text_query_all_configured(query)`` returns that is
    NOT the active slot — the QUERY-side fan-out (v0.2.101), so each slot's
    vector carries THAT model's query prefix. Before v0.2.101 this used the
    DOCUMENT fan-out, so the logged ``other_query_emb`` was unprefixed while a
    retrieval in that slot is prefixed — RL training data diverged from
    inference (caller audit Gap 1). The other slot's (source, model, dim) is
    derived via the EmbeddingService slot maps.

    ``query_task`` (v0.2.101) is the ``chunking.QUERY_TASKS`` key of the search
    that produced this event (``kg_search`` for the MCP/CLI tools,
    ``hook_injection`` for the pre-edit/pre-bash hooks); ``None`` →
    ``QUERY_TASK_DEFAULT``. It must match the task the retrieval vector used so
    the twin is the same vector a retrieval in that slot would log.

    Soft-fail: any resolver error → None (no dual-log this call), never raises.

    ``embed_budget_s`` (v0.2.100, the hook/CLI path): cap the secondary query
    embed at this many seconds. The embed then runs on a DAEMON thread rather
    than the loop's default executor, because ``asyncio.run`` joins the default
    executor on shutdown — a hung embedding call would hold a short-lived hook
    process open past its budget even after ``wait_for`` gave up on it. ``None``
    (the MCP tools) keeps the unbounded ``asyncio.to_thread`` path.

    Every case where the twin was WANTED (dual-log on, a distinct secondary
    configured) but cannot be produced is recorded in the RL telemetry loss
    ledger (``vco_lib.rl_telemetry_loss``), so "fewer twins" is never
    confused with "twins lost". The gate being off is not a loss.
    """
    if not server._resolve_dual_rl_log_enabled():
        return None
    # R2-17: short-circuit BEFORE the embed fan-out when no distinct OTHER slot
    # can exist. ``configured_text_models()`` is the env-only SSOT for "which
    # text slots a write populates"; when it resolves to a single model (the
    # common single-model config: qwen3 active, no distinct secondary), the fan-out
    # below would embed the query only to find no other slot and return None —
    # one wasted query-embed per search. Skip it. This is cheap (env reads, no
    # embedding) and mirrors the write-side slot set exactly.
    try:
        from vco_lib.embedding_service import configured_text_models
        if len(configured_text_models()) <= 1:
            return None
    except Exception as exc:  # noqa: BLE001 — probe failure must not break logging
        # Fall through to the full fan-out (fail-open): a broken probe must not
        # silently disable dual-log, only skip the optimization.
        server.logger.debug(
            "_resolve_dual_rl_log_inputs: configured_text_models probe raised "
            "(%s) — falling through to the full fan-out", exc
        )
    try:
        svc = server._get_embedding_service()
        if svc is None:
            _record_dual_skip("no_embedding_service", task_type)
            return None
        # v0.2.101 (caller audit Gap 1): the QUERY-side fan-out, so each
        # secondary slot's vector carries THAT model's query prefix + the same
        # task wording as the search that produced this event. The document
        # fan-out used here before logged an unprefixed twin query while
        # retrieval is prefixed — training data diverged from inference.
        # W5R-07: the caller already holds the ACTIVE vector, so the active
        # slot is NOT re-embedded (include_active=False) — on the 1 s hook
        # budget that second active embed was pure waste.
        from claude_mcp_servers.weaviate_mcp.chunking import QUERY_TASK_DEFAULT

        _embed = functools.partial(
            svc.embed_text_query_all_configured,
            include_active=False,
            task=query_task or QUERY_TASK_DEFAULT,
        )
        if embed_budget_s is None:
            slots = await asyncio.to_thread(_embed, query)
        else:
            slots = await _call_in_daemon_thread(
                _embed, query, timeout_s=embed_budget_s
            )
    except asyncio.TimeoutError:
        _record_dual_skip("secondary_embed_timeout", task_type, budget_s=embed_budget_s)
        return None
    except Exception as exc:  # noqa: BLE001
        server.logger.debug("_resolve_dual_rl_log_inputs: embed fan-out raised (%s)", exc)
        _record_dual_skip("secondary_embed_failed", task_type)
        return None
    if not slots:
        _record_dual_skip("secondary_embed_empty", task_type)
        return None
    # Pick the OTHER slot: the single non-active text slot with a vector.
    others = [
        (slot, vec) for slot, vec in slots.items() if slot != active_slot and vec
    ]
    if not others:
        _record_dual_skip("secondary_embed_empty", task_type)
        return None
    # Deterministic pick when multiple secondaries exist (e.g. qwen3 + openai):
    # the first by sorted slot name. Multiple secondaries is an edge case; the
    # offline corpus is partitioned by source so picking one is correct (the
    # others simply aren't dual-logged this cycle).
    others.sort(key=lambda kv: kv[0])
    other_slot, other_query_emb = others[0]
    try:
        from vco_lib.embedding_service import TEXT_SLOT_MAP
    except Exception as exc:  # noqa: BLE001
        server.logger.debug("_resolve_dual_rl_log_inputs: slot-map import raised (%s)", exc)
        return None
    # Resolve the other slot's short source + model + dim. Map slot -> source
    # short tag the SAME way EmbeddingService.text_model_short_id does, and
    # model/dim via the first TEXT_SLOT_MAP entry that targets this slot.
    other_source = server._slot_short_source(other_slot)
    other_dim = 0
    for _substr, slot, dim in TEXT_SLOT_MAP:
        if slot == other_slot:
            other_dim = dim
            break
    other_model = server._other_model_for_source(other_source)
    if not other_dim:
        other_dim = server._embedding_dim_for(other_model)
    return {
        "other_slot": other_slot,
        "other_source": other_source,
        "other_dim": other_dim,
        "other_model": other_model,
        "other_query_emb": other_query_emb,
    }

def _dual_rl_log_expected() -> bool:
    """True iff a dual-log twin is WANTED for this process: the gate is on AND a
    distinct secondary text slot is configured (the same two checks
    ``_resolve_dual_rl_log_inputs`` makes before embedding). Callers that skip
    the twin for their own reason (an oversized hook query) use this to decide
    whether the skip is a loss worth recording. Probe failure → True (record:
    an over-count is visible and harmless, a silent under-count is the defect).
    """
    if not server._resolve_dual_rl_log_enabled():
        return False
    try:
        from vco_lib.embedding_service import configured_text_models

        return len(configured_text_models()) > 1
    except Exception:  # noqa: BLE001
        return True


def _record_dual_skip(reason: str, task_type: str = "", **detail) -> None:
    """Record a wanted-but-not-produced dual-log twin. Never raises."""
    try:
        from vco_lib.rl_telemetry_loss import KIND_DUAL_SKIP, record_loss

        record_loss(KIND_DUAL_SKIP, reason, task_type=task_type or None, **detail)
    except Exception as exc:  # noqa: BLE001
        server.logger.debug("dual-log skip could not be recorded (%s)", exc)


async def _call_in_daemon_thread(fn, *args, timeout_s: float):
    """Run blocking ``fn(*args)`` on a DAEMON thread, awaiting at most ``timeout_s``.

    Raises ``asyncio.TimeoutError`` past the budget. The thread is abandoned,
    not joined: unlike ``asyncio.to_thread`` (default executor, joined by
    ``asyncio.run`` at shutdown) a daemon thread cannot keep a short-lived
    hook process alive. A late result is dropped on the floor.
    """
    import threading

    loop = asyncio.get_running_loop()
    fut: "asyncio.Future" = loop.create_future()

    def _settle(setter, value):
        if not fut.done():
            setter(value)

    def _runner():
        try:
            result = fn(*args)
        except BaseException as exc:  # noqa: BLE001 — relayed to the awaiter
            try:
                loop.call_soon_threadsafe(_settle, fut.set_exception, exc)
            except RuntimeError:
                pass  # loop already closed — the caller gave up long ago
            return
        try:
            loop.call_soon_threadsafe(_settle, fut.set_result, result)
        except RuntimeError:
            pass

    threading.Thread(target=_runner, name="dual-rl-embed", daemon=True).start()
    return await asyncio.wait_for(fut, timeout=timeout_s)


async def resolve_and_enrich_dual(
    nodes: "list[dict]",
    *,
    query: str,
    query_vector: "list[float] | None",
    active_slot: str,
    model_name: str,
    embed_budget_s: "float | None" = None,
    backfill_other: bool = True,
    task_type: str = "",
    query_task: "str | None" = None,
) -> "dict | None":
    """THE one home for "resolve the dual-RL-log inputs, then enrich" (v0.2.100 F1).

    Every KG-search entry point calls this — the MCP ``hybrid_search`` and
    ``semantic_graph_search`` tools, the hook/CLI ``rl_kg_search.py`` (pre-edit,
    pre-bash, pre-tool-use, subagent-start) and ``search_knowledge.py``. Before
    v0.2.100 only the two MCP tools carried this block (twice, inline), so the
    hook paths — ~99% of retrievals — never produced the other slot's twin.

    Steps: (1) resolve the other slot's inputs through the SAME gate the MCP
    always used (``_resolve_dual_rl_log_enabled`` — the env projected from the
    launcher's module_settings → app_state default into the project's
    ``.claude/settings.json`` env / ``.claude/env``); (2) run the shared
    ``_rl_enrich_nodes_with_linked_embs`` once, attaching the other slot's
    per-node vectors from the SAME batched fetch when (1) produced inputs.

    Returns the dual-inputs dict (thread it into ``RerankRequest`` via
    ``search_pipeline.dual_log_request_fields``) or None for the single-log path.

    ``query_task`` (v0.2.101) is the ``chunking.QUERY_TASKS`` key of THIS
    search — it must match the task the retrieval query vector used, so the
    twin query vector equals what a retrieval in that slot would produce. The
    MCP/CLI tools default to ``kg_search`` (matching ``_get_search_vector``'s
    default); the hook passes ``hook_injection``.

    Hook/CLI callers pass ``embed_budget_s`` (≈1 s) and ``backfill_other=False``:
    the lazy other-slot backfill re-embeds whole nodes and must never run on a
    latency-bounded hook. Enrichment failure is soft (DEBUG) — it never breaks
    the user-facing search.
    """
    dual = await server._resolve_dual_rl_log_inputs(
        query,
        active_slot,
        embed_budget_s=embed_budget_s,
        task_type=task_type,
        query_task=query_task,
    )
    try:
        server._rl_enrich_nodes_with_linked_embs(
            nodes,
            query_emb=query_vector,
            active_slot=active_slot,
            model_name=model_name,
            other_slot=(dual or {}).get("other_slot", ""),
            other_query_emb=(dual or {}).get("other_query_emb"),
            other_model_name=(dual or {}).get("other_model", ""),
            backfill_other=backfill_other and dual is not None,
        )
    except Exception as exc:  # noqa: BLE001 — enrichment is best-effort telemetry
        server.logger.debug(
            "resolve_and_enrich_dual: RL enrich failed (%s); proceeding without linked_embs",
            exc,
        )
    return dual


def _slot_short_source(slot: str) -> str:
    """Map a named-vector slot to its short RL embedding-source tag.

    Mirrors ``EmbeddingService.text_model_short_id``'s slot-driven dispatch
    (the canonical mapping) so the dual-log other-slot event carries the SAME
    short tag the offline loader partitions by.
    """
    s = (slot or "").lower()
    if s == "qwen3_embed":
        return "qwen3"
    if s == "arctic2_embed":
        return "arctic"
    if s == "openai_text_embed":
        return "openai"
    if s == "codesage_embed":
        return "codesage"
    if "arctic" in s:
        return "arctic"
    if "qwen3" in s:
        return "qwen3"
    if "openai" in s:
        return "openai"
    return "legacy"

async def _rl_cache_and_rerank(
    task_id: str,
    query: str,
    all_nodes: list[dict],
    limit: int,
    *,
    failure_mode: str | None = None,
    failed_collections: list[str] | None = None,
    query_emb: list[float] | None = None,
    dual_log_inputs: "dict | None" = None,
) -> list[dict]:
    """
    V52-J Edit 2 (2026-06-09): thin adapter that delegates to the canonical
    rerank-and-emit pipeline in ``claude_mcp_servers.rl_client.search_pipeline``.

    The pre-v0.2.52 body (tier gate + per-project toggle + rerank + telemetry +
    citation cache populate, all inline) has been moved verbatim into
    ``search_pipeline.rerank_and_emit()`` so every KG-search entry point
    (MCP ``hybrid_search`` / ``semantic_graph_search``, the CLI scripts
    ``rl_kg_search.py`` and ``search_knowledge.py``, PreToolUse hooks that
    invoke those CLIs) shares one canonical chokepoint instead of each
    re-implementing the orchestration. See ``search_pipeline.py`` module
    docstring for full rationale.

    Call sites (4 of them in this file, search ``_rl_cache_and_rerank``)
    only care about the returned ``list[dict]`` — they don't see the
    ``RerankResult`` diagnostic fields (``rl_used``, ``emit_success``)
    at all. The pre-v0.2.52 inline body was preserved as
    ``_rl_cache_and_rerank_LEGACY_v0251`` for one commit during the
    refactor and removed in the follow-up; full history in git log.
    """
    # Lazy import keeps the rl_client → server.py edge from becoming a
    # circular dep at module-load time (search_pipeline lazy-imports back
    # into this module to reach _rl_node_content_cache et al).
    from claude_mcp_servers.rl_client.search_pipeline import (
        RerankRequest,
        dual_log_request_fields,
        rerank_and_emit,
    )

    # v0.2.71 Sweep-C dual-log: when the caller resolved the other-slot inputs
    # (dual-log on AND dual-write on AND a distinct other slot exists), thread
    # them into the request so the pipeline emits the second (other-slot) event
    # on a ``:slot``-suffixed task_id. The per-node ``emb_other`` / ``cos_qn_other``
    # were attached upstream by ``_rl_enrich_nodes_with_linked_embs`` on these
    # same dicts. ``dual_log_inputs is None`` → bare single-log path (unchanged).
    req = RerankRequest(
        query=query,
        candidates=all_nodes,
        limit=limit,
        query_emb=query_emb,
        embedding_source=server.EMBEDDING_SOURCE,
        embedding_dim=server._embedding_dim_for(server.EMBEDDING_MODEL),
        embedding_model=server.EMBEDDING_MODEL,
        task_id=task_id,
        task_type="mcp_interactive",
        failure_mode=failure_mode,
        failed_collections=failed_collections or [],
        **dual_log_request_fields(dual_log_inputs),
    )
    result = await rerank_and_emit(req)
    return result.ranked
