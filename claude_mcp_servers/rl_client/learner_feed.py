# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Hand one computed citation to the project's reranker model (``/rl_update``).

The ONE home of "may this citation train the reranker, and has it been sent
already?" (v0.2.113, A-023). Both scorers of a citation call it: the MCP
answer monitor (``weaviate_mcp.rl_enrichment._rl_answer_monitor``) and the
turn-end drain (``scripts/rl_drain_citations.py``), which scores nearly all of
them. Before, only the monitor sent anything, so the reranker saw a fraction
of a percent of the project's citations.

A citation is sent when ALL of these hold:

* it is trainable: nodes, query vector and answer cosines are there, at least
  one node was SHOWN to the agent (``shown_rank``), it is a knowledge-graph
  search (the reranker does not rank code), and it is not a soft label (the
  learner gives every event full weight, and the gate was validated on a
  replay without them: ``training/transfer.py::replay_project``);
* learning is on: online training is not switched off and reranking is on for
  the project (:func:`learning_enabled`). Off = no container call at all;
* the container is wired and its negotiated verdict is ``compatible`` (the
  rule of the rerank itself, ``search_pipeline._negotiate_cached``);
* the citation is this project's, in the vector space of the client;
* it was not sent before (:func:`claim_send`, a marker file per task).

Never raises. A failed send is not repeated: whether the container took the
event is unknown then, and a duplicate would count twice in the record that
decides whether the model may serve.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "DrainFeed",
    "SENT_SUFFIX",
    "claim_send",
    "learning_enabled",
    "send_citation",
    "skip_reason",
]

#: ``<drain state dir>/<task>`` + this: the citation of ``task`` was handed to
#: the reranker. Swept by ``rl_drain_citations.sweep_drain_state``.
SENT_SUFFIX = ".rl_sent"

SENT = "sent"
#: Outcomes that would repeat for every further citation of one drain run.
_STOP = frozenset({"off", "no_container", "not_ready"})
#: One request that timed out is not a container that is down; two are.
_MAX_FAILED = 2


def _shown(node: Any) -> bool:
    rank = node.get("shown_rank") if isinstance(node, dict) else None
    return isinstance(rank, int) and not isinstance(rank, bool) and rank >= 0


def skip_reason(task_id: str, ctx: Any, citation: Any) -> Optional[str]:
    """Why this citation can never train the reranker, or ``None``. Pure."""
    if not task_id or not isinstance(ctx, dict) or not isinstance(citation, dict):
        return "incomplete"
    nodes = ctx.get("nodes")
    if not nodes or not ctx.get("query_emb") or not citation.get("cosine_sims"):
        return "incomplete"
    if ctx.get("retrieval_kind") == "code":
        return "code"
    if ctx.get("soft_label"):
        return "soft_label"
    if not any(_shown(n) for n in nodes):
        return "not_shown"
    return None


def learning_enabled() -> bool:
    """Online training is not switched off AND reranking is on for this
    project. Anything that cannot be read is off."""
    try:
        from . import search_pipeline, telemetry_writer

        return (not telemetry_writer._online_training_disabled()
                and search_pipeline._resolve_rl_enabled())
    except Exception as exc:  # noqa: BLE001 — cannot confirm the opt-in: off
        logger.debug("learner_feed: gate probe raised (%s); off", exc)
        return False


def claim_send(task_id: str, project_root: "str | Path | None" = None) -> bool:
    """Take the one right to send ``task_id``: ``False`` when it was sent
    before, by any process. The marker is created exclusively, so of two
    racing senders one wins. A marker that cannot be written means "do not
    send". With no project there is no pending queue either, so the caller is
    the only process that knows the task."""
    from .citation_pending import _safe, drain_state_dir

    d = drain_state_dir(project_root)
    if d is None:
        return True
    try:
        os.close(os.open(d / f"{_safe(task_id)}{SENT_SUFFIX}",
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        return True
    except OSError as exc:  # FileExistsError included
        logger.debug("learner_feed: %s not claimed for sending (%s)", task_id[:8], exc)
        return False


def _rl_client() -> Any:
    """The cached client for this project, or ``None`` without a container."""
    from . import search_pipeline

    client = search_pipeline._kg_server()._get_rl_client()
    return client if client is not None and getattr(client, "enabled", True) else None


async def send_citation(
    task_id: str,
    ctx: Any,
    citation: Any,
    *,
    project_root: "str | Path | None" = None,
    client: Any = None,
) -> str:
    """Send one computed citation to the project's model when it qualifies
    (module docstring). Returns ``"sent"`` or why not. Never raises.

    ``project_root``: the project whose pending queue held the citation
    (default: this process's project). ``client``: passed by a caller that
    has already checked :func:`learning_enabled` and holds the client."""
    try:
        reason = skip_reason(task_id, ctx, citation)
        if reason is not None:
            return reason
        if client is None:
            if not learning_enabled():
                return "off"
            client = _rl_client()
            if client is None:
                return "no_container"

        from . import search_pipeline

        # Each project has its own model: no project id would train nothing,
        # another project's citation would train the wrong model.
        project_id = client.project_id
        staged_id = ctx.get("project_id")
        if not project_id or (staged_id and staged_id != project_id):
            return "other_project"
        # Staged before the embedding model was changed: other vector space.
        model = ctx.get("active_model")
        if model and model != search_pipeline._kg_server().EMBEDDING_MODEL:
            return "other_embedding"
        verdict = await search_pipeline._negotiate_cached(client)
        if getattr(verdict, "status", None) != search_pipeline._NEGOTIATION_SCORING_STATUS:
            return "not_ready"
        if not claim_send(task_id, project_root):
            return "already_sent"
        resp = await client.rl_update_v3(
            task_id=task_id,
            # the path served the citation check here; the container has no use for it
            nodes_packed=[{k: v for k, v in n.items() if k != "file_path"}
                          if isinstance(n, dict) else n for n in ctx["nodes"]],
            query_emb=ctx["query_emb"],
            cosine_sims=citation["cosine_sims"],
            literal_cited=citation.get("literal_cited") or {},
            cross_encoder_cited=None,
            task_type=ctx.get("task_type") or "mcp_interactive",
        )
        if resp.ok and not resp.skipped:
            return SENT
        logger.debug("learner_feed: %s not taken (%s)", task_id[:8], resp.error or resp.skipped)
        return "failed"
    except Exception as exc:  # noqa: BLE001 — learning never breaks a citation
        logger.debug("learner_feed: sending %s raised (%s)", str(task_id)[:8], exc)
        return "failed"


class DrainFeed:
    """The sends of ONE drain run (synchronous caller).

    The switches and the client are looked up once, for the first citation
    that qualifies. An "off", a container that does not answer its health
    probe or a second failed request ends the sending for the run, so a container that is down costs
    one short health probe however many citations the run scores."""

    def __init__(self, project_root: "str | Path | None" = None) -> None:
        self._root = project_root
        self._client: Any = None
        self.stopped: Optional[str] = None
        self.sent = 0
        self._failed = 0

    def send(self, task_id: str, ctx: Any, citation: Any) -> str:
        """:func:`send_citation` for a drain. Never raises."""
        reason = skip_reason(task_id, ctx, citation) or self.stopped
        if reason is not None:
            return reason
        try:
            if self._client is None:
                if not learning_enabled():
                    self.stopped = "off"
                    return self.stopped
                self._client = _rl_client()
                if self._client is None:
                    self.stopped = "no_container"
                    return self.stopped
            status = asyncio.run(self._send(task_id, ctx, citation))
        except Exception as exc:  # noqa: BLE001 — the drain's result never depends on this
            logger.debug("learner_feed: drain send raised (%s)", exc)
            status = "failed"
        if status == SENT:
            self.sent += 1
            return status
        self._failed += status == "failed"
        if status in _STOP or self._failed >= _MAX_FAILED:
            self.stopped = status
            logger.warning(
                "the reranker did not take a citation (%s); the rest of this run is "
                "logged but not sent to it", status)
        return status

    async def _send(self, task_id: str, ctx: Any, citation: Any) -> str:
        try:
            return await send_citation(task_id, ctx, citation,
                                       project_root=self._root, client=self._client)
        finally:
            # The connection belongs to this call's event loop; the client
            # opens a new one next time.
            await self._client.aclose()
