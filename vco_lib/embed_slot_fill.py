# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Named-vector slot fill — the store-agnostic core shared by the code graph
(:mod:`vco_lib.code_embed_model`) and the knowledge graph
(:mod:`vco_lib.kg_embed_model`).

v0.2.102 W6-I. Both stores follow one design (owner ruling 2026-10-10): a
RECORDED model whose slot is complete serves searches, the selected TARGET is
filled additively into its own named vector, and the record flips once the
target's slot is complete. What that design needs from Weaviate is the same for
both stores, so it lives here once:

* :func:`declared_slots` — which named vectors a class declares (REST schema);
* :func:`sample_slot_population` — per slot, how many of the sampled objects
  hold it (``{slot: (dim, count)}`` + the sample size) — a cheap live read,
  never a completeness proof;
* :func:`sample_common_vectors` — the slots populated on EVERY sampled object
  (the every-object filter over :func:`sample_slot_population`);
* :func:`object_count` — the GraphQL aggregate count;
* :func:`scan_slot_counts` — the objective completeness measure: a cursor scan
  counting, per slot, the objects that hold a vector there;
* :func:`ensure_slot` — check or make (additively) a set of classes declare a
  slot (:func:`vco_lib.weaviate_schema.add_named_vector_slot`: added in place,
  no class is dropped, recreated or copied);
* :func:`same_model` — "do two model ids embed into the same vector space?".

Every reader soft-fails to "no verdict" (``None`` / ``{}`` / ``0``) — never a
guess. Callers decide what an absent verdict means.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Optional

from vco_lib.codegraph_cursor import iter_class
from vco_lib.kg_vector_slot import collection_vector_slots


def declared_slots(name: str, weaviate_url: Optional[str]) -> Optional[set]:
    """Named-vector slots ``name`` declares; ``None`` when the class does not
    exist (or the schema cannot be read)."""
    from vco_lib import weaviate_helpers as _wh

    schema = _wh.fetch_schema(name, weaviate_url=weaviate_url)
    if schema is None:
        return None
    return set((schema.get("vectorConfig") or {}).keys())


#: Where :func:`slot_filled_to_the_end` starts reading: ids are spread evenly,
#: so the last sixteenth of a class starts at ``f``. A small class may have no
#: object there; the next cursor is then earlier, the last one the start.
_TAIL_CURSORS = tuple(f"{c}0000000-0000-0000-0000-000000000000" for c in "fc80")


def slot_filled_to_the_end(name: str, weaviate_url: Optional[str], slot: str,
                           limit: int) -> Optional[bool]:
    """Do ``limit`` objects near the END of ``name`` all hold ``slot``?

    A fill writes objects in cursor order, so the first page of a class is full
    as soon as the fill has begun: a sample of it says nothing about the rest.
    The end is filled last. ``None`` when it could not be read."""
    for cursor in _TAIL_CURSORS:
        population, sampled = sample_slot_population(name, weaviate_url, limit, after=cursor)
        if sampled > 0:
            return population.get(slot, (0, 0))[1] == sampled
    return None


def sample_slot_population(
    name: str, weaviate_url: Optional[str], limit: int, *, after: Optional[str] = None,
) -> "tuple[dict[str, tuple[int, int]], int]":
    """``({slot: (dim, objects_holding_it)}, sampled)`` for up to ``limit``
    stored objects — the per-slot populations of ONE sample, in first-seen
    order, from the start of the class or from the ``after`` id on.
    ``({}, 0)`` on an empty class or any failure (no verdict, never a
    guess).

    This is the raw read; the two consumers differ in what they conclude:
    :func:`sample_common_vectors` keeps only the slots EVERY sampled object
    holds, while the KG's live record read
    (:func:`vco_lib.kg_embed_model.record_from_live`) follows a MAJORITY slot,
    so a handful of objects rewritten target-only cannot empty the answer
    (W6-J, review F1)."""
    from vco_lib.codegraph_cursor import NIL_UUID, CursorUndeterminable, rest_first_page

    try:
        # v0.2.107 (CG-2): from the nil-uuid cursor - a cursorless sample read
        # returned nothing on a populated class.
        objs = rest_first_page(
            name, "embed_slot_fill.sample_slot_population", limit=limit,
            include_vector=True, after=after or NIL_UUID, weaviate_url=weaviate_url,
        )
    except CursorUndeterminable:
        return {}, 0
    population: "dict[str, tuple[int, int]]" = {}
    for obj in objs:
        vectors = obj.get("vectors") or {}
        for slot, vec in vectors.items():
            if isinstance(vec, list) and vec:
                dim, count = population.get(slot, (len(vec), 0))
                population[slot] = (dim, count + 1)
    return population, len(objs)


def sample_common_vectors(name: str, weaviate_url: Optional[str], limit: int) -> "dict[str, int]":
    """``{slot: dim}`` for the named vectors populated on EVERY sampled stored
    object (up to ``limit``) — a slot some sampled object lacks is not a
    complete slot. ``{}`` on an empty class or any failure."""
    population, sampled = sample_slot_population(name, weaviate_url, limit)
    if sampled <= 0:
        return {}
    return {slot: dim for slot, (dim, count) in population.items() if count == sampled}


def object_count(name: str, weaviate_url: Optional[str]) -> int:
    """Objects in ``name``, read through the ONE count helper
    (:func:`vco_lib.weaviate_helpers.http_count_objects`); a class the schema
    endpoint reports absent counts 0. Raises ``RuntimeError`` when the count
    cannot be read - never a made-up 0 (v0.2.107: a non-200 used to read 0).
    Every caller wraps this for a display line or a size hint."""
    from vco_lib import weaviate_helpers as _wh

    count = _wh.http_count_objects(name, weaviate_url, absent_is_zero=True)
    if count is None:
        raise RuntimeError(f"object count of {name} could not be read")
    return count


def _default_client():
    from vco_lib import weaviate_helpers as _wh

    return _wh.connect_v4()


def scan_slot_counts(
    collections: Iterable[str], slots: Iterable[str], *,
    client_factory: Optional[Callable[[], Any]] = None,
) -> "Optional[tuple[dict[str, int], int]]":
    """``({slot: filled}, total)`` across ``collections`` (missing classes are
    skipped): per slot, the objects holding a vector there, vs all objects.

    Weaviate cannot filter on "vector missing", so this is a cursor scan
    (:func:`vco_lib.codegraph_cursor.iter_class`) that reads no property and
    only the wanted slots' vectors (v0.2.107: it used to read every vector of
    every row). ``None`` when Weaviate cannot be asked or a class could not be
    listed — never a guess."""
    wanted = list(dict.fromkeys(slots))
    client = None
    try:
        client = (client_factory or _default_client)()
        counts = {s: 0 for s in wanted}
        total = 0
        for name in collections:
            if not client.collections.exists(name):
                continue
            coll = client.collections.get(name)
            # Only slots the class declares can be asked for by name; an
            # unreadable config (or a class with one unnamed vector) keeps the
            # all-vectors read.
            have = collection_vector_slots(coll)
            ask: Any = [s for s in wanted if s in have] if have else True
            for obj in iter_class(
                coll, "embed_slot_fill.scan_slot_counts",
                return_properties=[], include_vector=ask,
            ):
                total += 1
                vec = obj.vector
                if not isinstance(vec, dict):
                    continue
                for slot in wanted:
                    if vec.get(slot):
                        counts[slot] += 1
        return counts, total
    except Exception:  # noqa: BLE001 — unreachable → no verdict
        return None
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def ensure_slot(
    collections: Iterable[str], slot: str, dim: int, catalog: Iterable[Any], *,
    model: str, add: bool, weaviate_url: Optional[str] = None,
    slot_adder: Optional[Callable[..., Any]] = None,
    declared: Optional[Callable[[str, Optional[str]], Optional[set]]] = None,
) -> Optional[str]:
    """Check (``add=False``) or make (``add=True``) every EXISTING class in
    ``collections`` declare ``slot``. Returns an error message, or None.

    The add is the in-place slot-add
    (:func:`vco_lib.weaviate_schema.add_named_vector_slot`: one schema PUT on
    the live class). It never drops, recreates or copies a class - true since
    v0.2.107; until then it was a drop + recreate + double copy. A Weaviate
    that cannot add the slot in place makes this return an error that says to
    update Weaviate. An unreachable Weaviate gives no verdict (the caller's own connect
    reports it); a class that does not exist yet needs no slot."""
    from vco_lib.weaviate_schema import AddSlotResult, NamedVectorSlot

    by_name = {s.name: s for s in catalog}
    if slot in by_name and by_name[slot].dim != dim:
        return (f"{model} is {dim}-dimensional but the slot it maps to "
                f"({slot}) is declared at {by_name[slot].dim}; pick a model whose "
                "dimension matches, or a different backend.")
    if slot_adder is None:
        from vco_lib.weaviate_schema import add_named_vector_slot as slot_adder
    read_declared = declared or declared_slots
    for name in collections:
        try:
            have = read_declared(name, weaviate_url)
        except Exception:  # noqa: BLE001
            return None
        if have is None or slot in have:
            continue
        if not add:
            return (f"{name} does not declare the {slot} named vector that {model} "
                    "embeds into — its stored vectors are from another model.")
        try:
            result = slot_adder(name, by_name.get(slot) or NamedVectorSlot(slot, dim),
                                weaviate_url=weaviate_url)
        except Exception as exc:  # noqa: BLE001
            return f"adding the {slot} named vector to {name} failed: {exc}"
        if result == AddSlotResult.DimMismatchError:
            return f"{name} already stores {slot} vectors of another dimension."
    return None


def same_model(
    a: str, b: str, slot_of: Callable[[str], "tuple[str, int]"],
    norm: Callable[[str], str], shared_slots: "Iterable[str]",
) -> bool:
    """True when two model ids embed into the same vector space: same slot and
    dim, and — in a slot several models share — the same model name."""
    sa, da = slot_of(a)
    sb, db = slot_of(b)
    if (sa, da) != (sb, db):
        return False
    return sa not in set(shared_slots) or norm(a) == norm(b)


def counters_complete(counts: Mapping[str, int], total: int, slot: str) -> bool:
    """A slot is COMPLETE when every one of a non-empty set of objects holds
    it. An empty set proves nothing (no flip onto a slot no object proves)."""
    return total > 0 and int(counts.get(slot, 0)) == total


#: The ledger row for a self-heal half that could not run (v0.2.102 W6-R).
SELF_HEAL_FAILED_CID = "embed_self_heal_failed"


def _self_heal_failure(half: str, exc: BaseException) -> "tuple[str, str]":
    """``(stderr line, remedy)`` for a self-heal half that raised. A missing
    module is a BROKEN install (VCO's runtime ships every dependency these
    halves import), named with the module and the repair; anything else is
    named with its type and message."""
    if isinstance(exc, ImportError):
        mod = getattr(exc, "name", None) or str(exc)
        remedy = ("re-run the orchestrator update (`python install.py --update` from the "
                  "orchestrator root), which installs VCO's Python requirements into the venv "
                  "this bundle ran with; then re-run the bundle update")
        return (f"broken install: the {half} embedding self-heal could not import `{mod}` "
                f"({type(exc).__name__}: {exc}) — {remedy}", remedy)
    remedy = "re-run the bundle update; if it repeats, report the error to VCO"
    return (f"the {half} embedding self-heal failed ({type(exc).__name__}: {exc}) — {remedy}",
            remedy)


def reconcile_folder_embeddings(folder: Any, *, dry_run: bool = False) -> None:
    """The bundle run's embedding-model self-heal, for BOTH stores (every
    ``install-bundle`` and the root bundle inside install.py): the code graph
    (:func:`vco_lib.code_embed_model.reconcile_folder_code_embedding`) and the
    KG collections (:func:`vco_lib.kg_embed_model.reconcile_folder_kg_embedding`).
    No embedding happens here; each half soft-fails on its own.

    v0.2.102 W6-R: "on its own" is enforced HERE — each half (its import
    included) runs in its own guard, so neither can abort the bundle run nor
    stop the other. A failure is LOUD, never silent: one stderr line naming
    what failed (a missing module is named as a broken install, with the
    repair) and an ``embed_self_heal_failed`` ledger row. A later run in which
    both halves complete resolves that row (paired resolution)."""
    import sys

    def _code(f: Any, dr: bool) -> None:
        from vco_lib.code_embed_model import reconcile_folder_code_embedding
        reconcile_folder_code_embedding(f, dry_run=dr)

    def _kg(f: Any, dr: bool) -> None:
        from vco_lib.kg_embed_model import reconcile_folder_kg_embedding
        reconcile_folder_kg_embedding(f, dry_run=dr)

    failures: "list[tuple[str, str, str]]" = []
    for half, run in (("code-graph", _code), ("KG", _kg)):
        try:
            run(folder, dry_run)
        except Exception as exc:  # noqa: BLE001 — one half must never abort the bundle
            line, remedy = _self_heal_failure(half, exc)
            print(f"   [vct] {line}", file=sys.stderr)
            failures.append((half, line, remedy))
    if dry_run:
        return
    _record_self_heal_outcome(folder, failures)


def _record_self_heal_outcome(folder: Any, failures: "list[tuple[str, str, str]]") -> None:
    """Emit the ``embed_self_heal_failed`` row for this run's failures, or
    resolve a previous one when both halves completed. Ledger I/O is
    best-effort (the stderr line above already reached the user)."""
    import sys
    from pathlib import Path

    try:
        from vco_lib import deferral_emit as _de

        if not failures:
            from vco_lib.deferral_report import DeferralReport

            if DeferralReport.read(Path(folder)).has_condition(SELF_HEAL_FAILED_CID):
                _de.resolve_conditions(Path(folder), (SELF_HEAL_FAILED_CID,))
            return
        from vco_lib.deferral_report import DeferralEntry

        _de.emit(Path(folder), DeferralEntry(
            condition_id=SELF_HEAL_FAILED_CID,
            title="Embedding-model self-heal could not run",
            detected="\n".join(f"- {half}: {line}" for half, line, _r in failures),
            why_deferred=(
                "The bundle update checks, for the code graph and the KG, that each "
                "collection is searched with the model its vectors were embedded with "
                "and schedules the fill of a newly selected model. The half named above "
                "did not run, so that check was skipped this time; searches keep the "
                "model recorded before. The rest of the bundle update completed."),
            command_to_apply="# " + failures[0][2],
            severity="warning",
        ))
    except Exception as exc:  # noqa: BLE001
        print(f"   [vct] could not record {SELF_HEAL_FAILED_CID}: {exc}", file=sys.stderr)
