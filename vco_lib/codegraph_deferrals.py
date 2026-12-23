# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The code-graph analyzer's deferral tenancy — emit + paired clear.

ONE home for the three ledger operations `templates/scripts/analyze_code_graph.py`
owns (v0.2.91 wave-3). They lived inline in the analyzer, which the
`tests/test_analyze_code_graph_ratchet.py` ratchet caps: "put the new logic in
a ``vco_lib`` module the analyzer imports, not inline". The wave-3 MAJOR-1 fix
needed a THIRD one (the paired clear), so the whole family moved here and the
analyzer keeps three thin wrappers.

v0.2.95 F1 folded a FOURTH consequence of a completed walk — the code-graph
half-stamp of ``chunker_preset_overhaul_pending`` — into
:func:`record_successful_walk` beside the paired clear, rather than adding a
second call site to the capped monolith. Same trigger point, one line at the
analyzer. v0.2.107: the half is recorded in the WALKED project
(``walked_root``), not in the ledger root — see :func:`record_successful_walk`.
v0.2.112: a COMPLETED walk that created ALL the project's classes is a first full
walk and records that half too — see :func:`first_full_walk_certifies`.

The tenancy
-----------
Two conditions, one owner:

* ``code_graph_no_embedding_backend`` — the analyzer could not construct an
  :class:`~vco_lib.embedding_service.EmbeddingService` at all.
* ``code_graph_code_backend_unreachable`` — it constructed one, and then found
  the backend serving the CODE slot unreachable. A distinct condition because
  a CodeEmbed container can be down while Ollama is up, and the remediation
  command differs.

Both emit and then ``return 0``: a missing backend is a soft-fail at the
install boundary, never a failed install.

Why the CLEAR belongs here too (MAJOR-1)
----------------------------------------
Because both skip paths exit 0, an exit code says NOTHING about whether the
walk happened. Before this, the only thing that ever resolved these conditions
was :mod:`vco_lib.deferral_retry` treating that zero exit as success — so a
retry launched while the backend was still down deleted (and tombstoned) the
entry the child had just re-written, and logged "completed" for work that never
ran. :func:`clear_backend_deferrals` is the missing pair: the analyzer calls it
at the one point that proves the walk happened, and the dispatcher now reads
the LEDGER rather than the exit code.

WHICH ledger — one root for emit AND clear (MAJOR-A)
----------------------------------------------------
Every function here takes an explicit ``install_root``, and the analyzer must
pass the SAME value to all three. It historically derived that value from
``$VCT_ORCHESTRATOR_ROOT`` (else ``repo_path``), which is right for a direct
invocation and wrong for a RETRY:

* A launcher-/bundle-managed user project P emits into P's ledger — the
  launcher deliberately leaves ``VCT_ORCHESTRATOR_ROOT`` unset
  (``codegraph.rs``), so ``install_root`` IS P.
* A session-start retry (:mod:`vco_lib.deferral_retry`) runs with the session
  env, which DOES carry ``VCT_ORCHESTRATOR_ROOT`` (projected via
  ``.claude/env``), and the analyzer child inherits it.

So the retried child cleared — and re-emitted — in the ORCHESTRATOR clone: a
cross-ledger resolve made on P's evidence, while the dispatcher re-read P,
still found the entry, and returned INCONCLUSIVE on every attempt until the
cap burned and the false entry was immortal in P.

The fix is an argv seam: ``analyze_code_graph.py --deferral-root <folder>``
(``_resolve_deferral_root``), which the dispatcher pins to the folder whose
ledger it will re-read — the analyzer's counterpart to the
``KG_SYNC_PROJECT_ROOT`` pin ``retry_kg_seed`` already carried. Emit-root ==
clear-root == dispatcher-read-root, so a still-down retry's re-emit also lands
where the reader looks. Absent, resolution is unchanged.

Import contract
---------------
The analyzer imports this module INSIDE a ``try`` (as it already did for
``deferral_emit``) and prints a one-line note if the import fails. Ledger
bookkeeping must never change the analyzer's exit code.
"""
from __future__ import annotations

from pathlib import Path
from typing import Sequence

from vco_lib.containers import runtime_command_hint

#: The two condition ids the analyzer owns. Named once so the emitters and the
#: paired clear can never drift apart.
CODE_GRAPH_BACKEND_CIDS: tuple[str, ...] = (
    "code_graph_no_embedding_backend",
    "code_graph_code_backend_unreachable",
)

#: KG node every entry in this family points at.
_KG_REFS = ["knowledge/concepts/embedding-service-v0218.md"]


def clear_backend_deferrals(
    install_root: Path,
    condition_ids: Sequence[str] = CODE_GRAPH_BACKEND_CIDS,
) -> int:
    """Resolve the backend-skip conditions after a SUCCESSFUL analysis run.

    The NARROW clear (decision #12), mirroring
    ``sync_knowledge_graph.py::_clear_sync_deferral_no_backend``: the caller
    invokes this only after the analyzer walked the tree, wrote its objects and
    passed the data-loss gates — which is precisely the claim the entries deny.

    Resolving BOTH ids is correct regardless of which was emitted: a completed
    walk falsifies both premises, and resolving an absent id is a no-op.

    Returns the number of ids that were actually present (0 on any I/O error —
    ``resolve_conditions`` is itself soft-fail).
    """
    from vco_lib.deferral_emit import resolve_conditions

    return resolve_conditions(Path(install_root), tuple(condition_ids))


#: Default of :func:`record_successful_walk`'s ``walked_root``: "the caller
#: named no walked project" — the half goes to the ledger root, the pre-v0.2.107
#: behaviour direct callers rely on. Distinct from an explicit ``None``.
_LEDGER_ROOT: object = object()


def first_full_walk_certifies(*, classes_created: Sequence[str], scoped: bool) -> bool:
    """PURE: did this COMPLETED run build the project's code graph from nothing?

    True only when BOTH hold:

    * ``classes_created`` names EVERY ``Code*`` class of the project
      (``codegraph_vector_copy._CODEGRAPH_BASES``, the one class list): none
      existed when the run started. A graph with some classes present and one
      missing is reachable (the analyzer creates each class on its own and
      goes on when one fails); a plain walk then creates the missing one but
      hash-SKIPS the unchanged files behind the others, so rows planned by an
      older chunker stay and the re-chunk is still owed;
    * not ``scoped`` — it covered the WHOLE repo: no ``--only-file`` /
      ``--only-files-from`` / ``--language`` selection, no ``--incremental`` /
      ``--since-commit`` pass over part of the history.

    Why that retires the chunker re-sync's code-graph half
    (v0.2.112, fresh-install field report): the entry says "the stored
    code-graph entities were planned under an older chunker; re-chunk them".
    Classes born in this run hold only entities this run planned, with the
    CURRENT chunker, so there is no older-boundary row left to re-chunk — the
    owed work is not pending, it was never needed. Before this, the half was
    recorded only after a forced walk, so a project whose graph was built
    from scratch on the current VCO carried ``chunker_preset_overhaul_pending``
    until someone ran a destructive remedy for nothing.

    A PARTIAL run does not certify: a scoped walk over born-empty classes
    indexed part of the repo, and an interrupted one never reaches the caller
    (the analyzer's data-loss exits return first). In both cases the classes
    exist afterwards, so no later PLAIN walk certifies either: the entry stays
    until a whole-repo forced walk records the half. That errs towards an
    entry kept too long — never a wrong stamp.
    """
    if scoped or not classes_created:
        return False
    from vco_lib.codegraph_vector_copy import _CODEGRAPH_BASES

    # `<prefix>_CodeModule` → `CodeModule` (a bare basename stays itself).
    created = {name.rpartition("_")[2] for name in classes_created}
    return created.issuperset(_CODEGRAPH_BASES)


def record_successful_walk(
    install_root: Path, force_recreate: bool = False,
    whole_repo_rewalk: bool = False,
    walked_root: object = _LEDGER_ROOT,
    *, classes_created: Sequence[str] = (), scoped: bool = False,
    files_failed: int = 0,
) -> int:
    """Everything a COMPLETED analyzer walk owes the ledger, in one call.

    The analyzer reaches one point that proves the walk happened — after the
    data-loss gates, before ``return 0`` — and two conditions key off it. Both
    live here rather than as two call sites in the monolith the ratchet caps:

    * :func:`clear_backend_deferrals` — unchanged, always. A walk that wrote
      its objects falsifies "the backend was unreachable", whatever flags ran.
    * the code-graph half of ``chunker_preset_overhaul_pending`` (v0.2.95 F1),
      but ONLY under ``--force-recreate``. That distinction is the whole
      value: the remedy the entry prints is
      ``code-graph-analyze … --force-recreate`` precisely because an
      incremental walk hash-SKIPS unchanged entities, so it re-chunks nothing
      and proves nothing about stale boundaries. Stamping on a plain walk
      would retire the entry for work nobody did.

      v0.2.106: ALSO after a COMPLETED whole-repo ``--force-rewalk``
      (``whole_repo_rewalk`` — the analyzer passes the truthy result of
      ``codegraph_extractor_generation.stamp_after_walk``, which records only
      a clean whole-repo force walk — and never for a SELECTIVE one, v0.2.113,
      which skips the files that gain nothing). That walk bypasses the per-file gate and
      re-plans every entity with the CURRENT chunker; an entity whose chunks
      changed gets new chunk hashes and re-embeds, one whose chunks did not is
      hash-skipped — the same re-chunk the drop-and-rebuild buys, without
      dropping the graph first. The extractor-generation rung for a chunker
      bump triggers exactly this walk on update, so the code-graph half
      retires on its own instead of waiting for a destructive command.

      v0.2.112: ALSO after a COMPLETED FIRST FULL WALK — one that created ALL
      the walked project's classes and covered the whole repo
      (:func:`first_full_walk_certifies`; the analyzer passes
      ``classes_created`` and ``scoped``). Those classes hold nothing planned
      by an older chunker, so the entry's owed work is provably not pending.
      A partial (scoped) or interrupted walk, or one that only added a missing
      class to an existing graph, records nothing.

    ``install_root`` is the ledger root the caller resolved
    (``--deferral-root``, else its default): emit-root == clear-root, the
    MAJOR-A invariant, so a retry cannot clear in one tree what another tree
    is read for.

    ``walked_root`` (v0.2.107) is where the half is RECORDED: the project
    whose repo this walk covered. The half is a fact about that project's
    graph, and the clear probe reads that project's
    ``.claude/state/chunker-resync.json`` — whereas the ledger root defaults
    to ``$VCT_ORCHESTRATOR_ROOT``, which every session-spawned walk inherits.
    Recording there left the half of every project except the orchestrator
    root unrecorded for ever (its entry could never clear) and retired the
    root's entry on other projects' walks. The analyzer passes ``repo_path``;
    an explicit ``None`` (a walk of an EXTRA code folder: it covered no
    project's own repo) records nothing. Omitted, the half goes to
    ``install_root`` as before.

    ``files_failed`` (v0.2.113): files the walk could not analyze. With one of
    them the walk is not recorded as holding every file of the folder.

    Returns what :func:`clear_backend_deferrals` returned. Never raises on the
    stamp leg — :func:`vco_lib.chunker_revision.record_resync_half` is
    soft-fail by contract and the analyzer's exit code must not depend on
    bookkeeping.
    """
    removed = clear_backend_deferrals(install_root)
    stamp_root = install_root if walked_root is _LEDGER_ROOT else walked_root
    first_full_walk = first_full_walk_certifies(
        classes_created=classes_created, scoped=scoped,
    )
    if (force_recreate or whole_repo_rewalk or first_full_walk) and stamp_root is not None:
        from vco_lib.chunker_revision import record_resync_half

        record_resync_half(Path(str(stamp_root)), "codegraph")
    if (not scoped and not files_failed
            and walked_root is not _LEDGER_ROOT and walked_root is not None):
        # v0.2.113: the graph now holds every file of this folder, because none
        # failed. A moved project's old rows are deleted only after this.
        from vco_lib.codegraph_source_purge import record_full_walk

        record_full_walk(Path(str(walked_root)))
    return removed


def emit_no_backend(install_root: Path, exc: BaseException) -> bool:
    """Emit ``code_graph_no_embedding_backend``.

    Written through the LOCKED emitter (:mod:`vco_lib.deferral_emit`) — the raw
    read-modify-write it replaced in v0.2.91 WP-B ran from a subprocess while
    install.py's own deferral finalize was live.
    """
    from vco_lib.deferral_emit import DeferralEntry, emit
    from vco_lib.embed_outage import ollama_remedy

    return emit(Path(install_root), DeferralEntry(
        condition_id="code_graph_no_embedding_backend",
        title="Code-graph analysis skipped: no embedding backend reachable",
        detected=(
            "analyze_code_graph.py could not reach any configured embedding "
            f"backend (CodeEmbed / the local model server / OpenAI). Error: {exc}"
        ),
        why_deferred=(
            "Soft-fail policy: install must never block on transient service "
            "unavailability. The code graph for this project will be empty "
            "until the next analysis run succeeds. See "
            "~/.claude/metrics/embedding_failures.jsonl for the per-backend "
            "diagnostic written by EmbeddingService."
        ),
        command_to_apply=(
            "# Restore the embedding backend named by the error, then re-run analysis:\n"
            f"# If CodeEmbed is stopped: {runtime_command_hint('start vco_code_embed')}\n"
            f"{ollama_remedy('the configured models', exc=exc)}\n"
            ".claude/scripts/code-graph-analyze . --project <name>"
        ),
        severity="warning",
        kg_node_refs=list(_KG_REFS),
    ))


def _service_hint(slot: str) -> tuple[str, str]:
    """(human name, restart command) for the backend serving ``slot``."""
    if "codesage" in slot:
        return (
            "CodeEmbed service (vco_code_embed container on port 11440)",
            runtime_command_hint("start vco_code_embed"),
        )
    if "openai" in slot:
        return (
            "OpenAI API",
            "# VCO's OpenAI embeddings need a key in VCO's own slot:\n"
            "vct can-read --key openai_api_key   # exit 0 = a key is present\n"
            "# to store one (value on stdin — never in argv or shell history):\n"
            "#   printf %s \"$KEY\" | vct set --shared --key openai_api_key",
        )
    from vco_lib.embed_outage import ollama_remedy

    return (
        "the local model server (vco_local_models container on port 11435)",
        ollama_remedy("the configured model"),
    )


def emit_code_backend_down(install_root: Path, slot: str, model: str) -> bool:
    """Emit ``code_graph_code_backend_unreachable``.

    Takes the slot + model as PRIMITIVES rather than an ``EmbeddingService``:
    this module then has no dependency on the service type, and the analyzer's
    wrapper stays the only place that knows how to read them off it.
    """
    from vco_lib.deferral_emit import DeferralEntry, emit

    service_hint, restart_cmd = _service_hint(slot)
    return emit(Path(install_root), DeferralEntry(
        condition_id="code_graph_code_backend_unreachable",
        title=f"Code-graph analysis skipped: {service_hint} not reachable",
        detected=(
            f"analyze_code_graph.py would write to slot '{slot}' "
            f"(model: {model}), but the backend serving that slot is "
            "currently unreachable. Refusing to proceed — a code graph with "
            "empty vectors is worse than no code graph (search would return "
            "all-zero scores)."
        ),
        why_deferred=(
            "Soft-fail policy: never produce a degraded code graph. Restart "
            "the service and re-run analysis."
        ),
        command_to_apply=(
            f"{restart_cmd}\n"
            ".claude/scripts/code-graph-analyze . --project <name>"
        ),
        severity="warning",
        kg_node_refs=list(_KG_REFS),
    ))


__all__ = [
    "CODE_GRAPH_BACKEND_CIDS",
    "clear_backend_deferrals",
    "emit_code_backend_down",
    "emit_no_backend",
    "first_full_walk_certifies",
    "record_successful_walk",
]
