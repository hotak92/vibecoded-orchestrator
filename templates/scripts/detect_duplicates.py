#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Duplicate Detection for Knowledge Graph

Finds potential duplicate nodes using:
1. Semantic similarity (>0.95 threshold)
2. Filename similarity (Levenshtein distance)
3. Title similarity

Usage:
    python detect_duplicates.py                    # Full scan
    python detect_duplicates.py --threshold 0.90   # Custom threshold
    python detect_duplicates.py --auto-merge       # Auto-merge high-confidence duplicates
"""

import os
import sys
from pathlib import Path
from typing import List, Dict
from datetime import datetime
import re

# weaviate_mcp is pip-installed as an editable package by install.py (A1, v0.2.38).
# This script uses the weaviate client directly, not weaviate_mcp symbols,
# so no sys.path manipulation is needed for claude_mcp_servers/.
#
# The legacy `~/.claude/workflow/scripts` entry below predates that layout and
# nothing in this file imports from it — but removing a sys.path entry is a
# shipped-behaviour claim, so it is only made STEERABLE here (v0.2.92
# W-CLAUDE), not deleted. Steerable matters because a sys.path entry outlives
# the import: once this module loads, EVERY later import in the process scans
# that directory, which under pytest meant scanning the developer's real home.
#
# `$VCT_CLAUDE_DIR` is parsed inline rather than imported from
# `vco_lib.paths.claude_user_dir` (its single source of truth) because a hard
# import HERE would be a MODULE-LEVEL dependency: `--help`, an argparse error,
# and every import of this file would then require vco_lib.
#
# v0.2.94 amends the older rationale, which said this script "has no other
# vco_lib import". It has one now — `_target_vector` resolves the named-vector
# slot through `vco_lib.kg_vector_slot` — but deliberately as a FUNCTION-LOCAL
# import inside the scan, so the requirement lands only where a verdict is
# actually being produced, and lands with a remedy instead of a bare
# ModuleNotFoundError at import. That is why this probe stays inline rather
# than being migrated: migrating it would hoist the dependency to module level.
# Same env key, same default: keep them equal.
_vct_claude_dir = os.environ.get("VCT_CLAUDE_DIR", "").strip()
sys.path.insert(0, str(
    (Path(_vct_claude_dir) if _vct_claude_dir else Path.home() / ".claude")
    / "workflow" / "scripts"
))

# v0.2.52 (Known Issue 6, Sub-issue A): silence
# ``AuthlibDeprecationWarning`` from ``weaviate-client``'s transitive
# ``authlib`` dep.  See ``claude_mcp_servers/weaviate_mcp/server.py``
# for the canonical filter rationale.
import warnings as _dd_warnings  # noqa: E402 - must follow the sys.path bootstrap above; this line OPENS the AuthlibDeprecationWarning filter block that must itself run before `import weaviate`
try:
    from authlib.deprecate import AuthlibDeprecationWarning as _AuthlibDeprecationWarning  # type: ignore
    _dd_warnings.filterwarnings("ignore", category=_AuthlibDeprecationWarning)
except ImportError:
    _dd_warnings.filterwarnings(
        "ignore",
        message=r".*authlib.*deprecated.*",
        category=DeprecationWarning,
    )

from weaviate.classes.query import Filter, MetadataQuery  # noqa: E402 - must follow the AuthlibDeprecationWarning filter block above, which MUST run before `import weaviate`

# Configuration
# ── MIRROR (category C) — must match `vco_lib/weaviate_helpers.py::
#    weaviate_url_default`, which is the SHARED HOME for this resolution.
#    Precedence: WEAVIATE_URL > WEAVIATE_PORT > the canonical port; an
#    empty/whitespace-only value at either level is UNSET, not a literal.
#
# Why a mirror and not a call: this is a MODULE-LEVEL constant, and the
# comment block above says why this file keeps no module-level `vco_lib`
# dependency — `--help`, an argparse error, and every import of this file
# would otherwise require vco_lib. Its one vco_lib use (`_target_vector`) is
# deliberately FUNCTION-LOCAL so the requirement lands only where a verdict
# is produced. Hoisting an import here would undo that.
#
# `tests/test_v0296_weaviate_url_port_precedence.py::TestShippedMirrorParity`
# EXECUTES these lines against the shared home on every case, so the two
# cannot drift.
_WEAVIATE_URL_ENV = (os.getenv("WEAVIATE_URL") or "").strip()
_WEAVIATE_PORT_ENV = (os.getenv("WEAVIATE_PORT") or "").strip()
WEAVIATE_URL = _WEAVIATE_URL_ENV or f"http://127.0.0.1:{_WEAVIATE_PORT_ENV or 8081}"
GRPC_PORT = int(os.getenv("GRPC_PORT", "50052"))
DEFAULT_SIMILARITY_THRESHOLD = 0.95
PROJECT_ROOT = Path(__file__).parent.parent.parent


# v0.2.21 Step 18 (caller migration): resolve KG collection via the
# launcher's vct-hub. Falls back to env when the hub is unreachable.
def _resolve_kg_collection() -> str:
    try:
        from vco_lib.project_config import resolve  # type: ignore[import-not-found]
        cfg = resolve(PROJECT_ROOT)
        return cfg.kg_collection or os.getenv("KG_COLLECTION", "KnowledgeGraph")
    except Exception:
        return os.getenv("KG_COLLECTION", "KnowledgeGraph")


COLLECTION_NAME = _resolve_kg_collection()


def levenshtein_distance(s1: str, s2: str) -> int:
    """Calculate Levenshtein distance between two strings"""
    if len(s1) < len(s2):
        return levenshtein_distance(s2, s1)

    if len(s2) == 0:
        return len(s1)

    previous_row = range(len(s2) + 1)
    for i, c1 in enumerate(s1):
        current_row = [i + 1]
        for j, c2 in enumerate(s2):
            # cost of insertions, deletions or substitutions
            insertions = previous_row[j + 1] + 1
            deletions = current_row[j] + 1
            substitutions = previous_row[j] + (c1 != c2)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row

    return previous_row[-1]


def normalize_title(title: str) -> str:
    """Normalize title for comparison"""
    # Remove special chars, lowercase, strip whitespace
    normalized = re.sub(r'[^a-zA-Z0-9\s]', '', title.lower())
    normalized = ' '.join(normalized.split())  # Normalize whitespace
    return normalized


def title_similarity(title1: str, title2: str) -> float:
    """Calculate title similarity (0.0 to 1.0)"""
    norm1 = normalize_title(title1)
    norm2 = normalize_title(title2)

    if not norm1 or not norm2:
        return 0.0

    # Calculate Levenshtein similarity
    max_len = max(len(norm1), len(norm2))
    distance = levenshtein_distance(norm1, norm2)
    similarity = 1.0 - (distance / max_len)

    return similarity


# ─── stdout is a MACHINE CONTRACT under --json (v0.2.92) ────────────────
#
# `--json` promises ONE JSON document on stdout; the launcher's
# `orchestrator_core::kg_check_duplicates` parses it. Until v0.2.92 the
# progress/diagnostic lines below were printed to stdout UNCONDITIONALLY,
# so every `--json` run emitted 4+ prose lines in front of the payload —
# in direct contradiction of this file's own comments ("Machine-readable
# mode: ONLY the JSON document on stdout"). Verified live 2026-09-05: a
# real `--json` run produced 5 prose lines before `{"threshold": ...}`.
#
# It "worked" only because the launcher salvaged with `stdout.find('{')`.
# That salvage is one exception away from being wrong: the error branch in
# `find_duplicates` prints `str(exc)` to this stream, and any exception
# whose text contains a `{` (a dict/JSON fragment — routine in HTTP/gRPC
# client errors) would make the salvage slice into the ERROR TEXT.
#
# Fix per the standing rule: human-facing lines go to STDERR when stdout
# is a document. Human (non-`--json`) runs are unchanged — the stream stays
# stdout — so nothing a terminal user sees moves.
_PROGRESS_TO_STDERR = False


def _progress(message: str = "") -> None:
    """Emit a human-facing progress/diagnostic line.

    Routed to stderr while ``--json`` is active so the JSON document is the
    only thing on stdout. Never use bare ``print()`` for progress in this
    module — that is the defect this exists to prevent.
    """
    print(message, file=sys.stderr if _PROGRESS_TO_STDERR else sys.stdout)


def _target_vector(collection) -> str:
    """The named-vector slot every vector query must target ("" = omit).

    v0.2.94 field defect: EVERY VCO knowledge collection is created with
    multiple named vectors, and Weaviate refuses a vector query on such a
    class unless the slot is named ("class X has multiple vectors, but no
    target vectors were provided"). This scanner never passed one, so it died
    on the FIRST ``near_object`` of every run — 792 nodes fetched, no verdict,
    on every install since named vectors shipped.

    Resolution lives in ONE home (``vco_lib.kg_vector_slot``) shared with
    ``kg-sync``'s writer, so a scan can never target a slot the sync did not
    populate. A module-level function, not a method: the doubles that drive
    ``find_duplicates`` supply a COLLECTION, and requiring them to also carry a
    detector method would make this logic untestable through the real scan.

    The import is function-local and re-raised with a remedy: this script's
    only other vco_lib use is soft (collection-name resolution), so a bare
    ImportError traceback here would read as a bug in the scanner rather than
    as the broken install it is. It is NOT softened into "query no slot" —
    that is the defect itself.
    """
    try:
        from vco_lib.kg_vector_slot import kg_query_target_vector
    except ImportError as exc:  # broken / partial install — never guess
        # Two distinct broken-install shapes reach here and the remedy is the
        # same for both, so the message names both rather than asserting the
        # one that happens to be more common: vco_lib absent from this
        # interpreter, OR present but predating v0.2.94 (a half-updated
        # install, which is what this looked like the first time it fired).
        raise RuntimeError(
            "vco_lib.kg_vector_slot is not importable from this interpreter "
            f"({exc}), so the named-vector slot to query cannot be resolved. "
            "Either vco_lib is missing here, or it predates v0.2.94. Re-run "
            "the orchestrator install (`python install.py --update`), or run "
            "this via `.claude/scripts/kg-duplicates`, which selects a venv "
            "that carries it."
        ) from exc

    slot = kg_query_target_vector(collection)
    if slot is None:
        # The schema read failed, so which vector to query is UNKNOWN. Guessing
        # the active slot would be a guess about the very thing that could not
        # be established — and on a legacy single-unnamed-vector class the
        # named kwarg is an error, so the scan would die naming a slot instead
        # of the read that failed. No verdict is the honest outcome.
        raise RuntimeError(
            f"cannot read the vector schema of collection {COLLECTION_NAME!r}, "
            "so the slot to query is unknown. Refusing to guess: a scan that "
            "queries the wrong vector reports duplicates that are not there, "
            "or none where there are. Check that Weaviate is reachable and "
            "that the collection exists."
        )
    return slot


def _wh_connect_v4(url: str, *, grpc_port: int, skip_init_checks: bool):
    """Connect through the ONE `connect_to_custom` home (A > B > C).

    `vco_lib.weaviate_helpers.connect_v4` owns the URL → (host, port,
    http_secure) parse that three shipped scripts used to hand-roll. Importing
    it here is not a new dependency: this script's wrapper already gates on
    `import weaviate, vco_lib`, and `_target_vector` above needs vco_lib on
    the very next call anyway. The ImportError is re-raised with the same
    remedy as `_target_vector`'s — a bare traceback from a connect would read
    as "Weaviate is down" when the real condition is a broken install.
    """
    try:
        from vco_lib.weaviate_helpers import connect_v4
    except ImportError as exc:  # broken / partial install — never guess
        raise RuntimeError(
            "vco_lib.weaviate_helpers is not importable from this interpreter "
            f"({exc}), so the Weaviate instance to scan cannot be resolved. "
            "Re-run the orchestrator install (`python install.py --update`), "
            "or run this via `.claude/scripts/kg-duplicates`, which selects a "
            "venv that carries it."
        ) from exc
    return connect_v4(
        url, grpc_port=grpc_port, skip_init_checks=skip_init_checks
    )


class DuplicateDetector:
    """Detect potential duplicate nodes in knowledge graph"""

    #: Set to the exception text when `find_duplicates` could not complete.
    #:
    #: v0.2.92: `find_duplicates` catches every exception, prints it and
    #: returns `[]`. That made a FAILED scan indistinguishable from a CLEAN
    #: one — the CLI exited 0 and reported "no duplicates" after a query
    #: error, and the launcher's modal read the same empty list as a verdict.
    #: Absent is not decided. The attribute is the evidence; `main` turns it
    #: into a non-zero exit so no caller can mistake one for the other.
    #: Class-level default so a doubles-based test that bypasses `__init__`
    #: still sees the attribute.
    scan_error: "str | None" = None

    #: Nodes that VANISHED between the snapshot and their own comparison, and
    #: were therefore never compared. A PARTIAL scan, not a failed one.
    #:
    #: v0.2.96 (field defect, 2026-09-22): the scan fetches every node's UUID
    #: up front, then issues one `near_object(<that uuid>)` per node. The hook
    #: that fires it (`route-touched-path.sh::_vco_route_knowledge_dup_scan`,
    #: every 10th knowledge write) launches it INTO the kg-sync burst it just
    #: scheduled, and `sync_knowledge_graph` upserts by delete-then-insert
    #: WITHOUT a fixed uuid — so a node re-synced mid-scan gets a new UUID and
    #: the snapshotted one stops existing. Weaviate answers a `near_object` on
    #: a nonexistent uuid with `nearObject params: vector not found`, and the
    #: single outer `except` turned that into "no verdict" for the whole run.
    #: One concurrently-edited node aborted a 761-node scan; the same scan run
    #: directly, seconds later against a quiet tree, completed.
    #:
    #: Tolerating it must not re-open the hole the v0.2.94 fix closed, so the
    #: count is LOUD: `main` refuses to print "clean" while it is non-zero,
    #: `--json` carries it, and the markdown report states it. Class-level
    #: default for the same reason as `scan_error`.
    nodes_skipped: int = 0

    #: Objects that ARE present but carry no vector in the slot this scan
    #: queries, and were therefore skipped PER OBJECT rather than aborting
    #: the run. A PARTIAL scan, not a failed one (v0.2.102, field defect
    #: observed on v0.2.101 2026-10-10: `nearObject params: vector not found
    #: for target: qwen3_embed` — one such object, and the WHOLE scan died
    #: with "no verdict"). Weaviate uses the SAME sentence for a vanished
    #: object (no trailing target) and for an object with no vector in the
    #: named slot, so the scan distinguishes them by asking the collection,
    #: never by reading the message.
    #:
    #: WHY an object can lack the target slot (determinable from the slots it
    #: DOES carry, recorded per object in ``has_slots``):
    #:   * it carries OTHER named slots only — written by a pre-v0.2.102
    #:     sync whose ACTIVE backend failed at call time so only a fallback
    #:     slot landed, or while a different embedding profile was active
    #:     before the collection recorded which model it is complete in.
    #:     v0.2.102 W6-I closed both producers going forward: a KG write
    #:     without the active vector now FAILS (`vco_lib.kg_embed_model.
    #:     complete_write_vectors`), and this scan queries the slot the
    #:     collection is RECORDED as complete in (`kg_vector_slot.
    #:     kg_query_target_vector`), so a profile switch whose new slot is
    #:     still filling no longer lands objects here. Rows written before
    #:     that remain until the next whole-tree `kg-sync --all` re-embeds
    #:     them (its active-slot gate) — hence the per-object skip stays.
    #:   * it carries NO slot at all — every embedding backend failed for
    #:     that write, or the object predates vectorization.
    #:
    #: Same loudness contract as `nodes_skipped`: `main` never prints
    #: "clean" while it is non-empty, `--json` carries it, and the markdown
    #: report states it. Class-level default (an empty tuple — immutable, so
    #: a doubles-based test that bypasses `__init__` can never share state)
    #: for the same reason as `scan_error`.
    objects_missing_vector: "tuple" = ()

    def __init__(self, similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD):
        """Initialize detector"""
        self.threshold = similarity_threshold
        # v0.2.96: this hand-rolled `connect_to_custom` hardcoded
        # `localhost:8081` while the module computed `WEAVIATE_URL` right
        # above (and a parity test pins that computation against
        # `vco_lib.weaviate_helpers.weaviate_url_default`). The constant was
        # therefore credited and inert: on a relocated Weaviate
        # (`WEAVIATE_PORT=8082`, the documented way) this scanner addressed
        # the canonical instance regardless, i.e. scanned the WRONG database
        # or none. One home for the connect, from the URL the module already
        # resolved. `skip_init_checks=False` keeps the pre-existing posture:
        # an unreachable Weaviate fails at connect, loudly, not later.
        self.client = _wh_connect_v4(
            WEAVIATE_URL,
            grpc_port=GRPC_PORT,
            skip_init_checks=False,
        )
        self.collection = self.client.collections.get(COLLECTION_NAME)

    def _node_is_gone(self, node_uuid: str) -> bool:
        """True only when *node_uuid* is CONFIRMED absent from the collection.

        The conservative half of the v0.2.96 race tolerance. Returning True
        downgrades a query failure to "skip this node"; every path that cannot
        POSITIVELY establish the object's absence returns False, which keeps
        the original exception and fails the scan. That direction matters:
        a False negative costs one aborted scan, a False positive would let a
        wrong-slot or dead-transport scan report "0 duplicates" — the exact
        lie this scanner has already been fixed for twice.

        Not a string match on Weaviate's message: `nearObject params: vector
        not found` is emitted BOTH for a missing object and for an object
        with no vector in the named slot (they differ only by a trailing
        `for target: <slot>`, which is a wording, not a contract).
        """
        try:
            fetch = self.collection.query.fetch_object_by_id
        except AttributeError:  # client too old to answer — cannot confirm
            return False
        try:
            return fetch(node_uuid) is None
        except Exception:  # noqa: BLE001 — probe failed, so nothing is confirmed
            return False

    def _object_vector_slots(self, node_uuid: str) -> "tuple | None":
        """The vector slot names one object ACTUALLY carries, or ``None``.

        ``None`` is the conservative answer of :meth:`_node_is_gone` applied
        to vectors: anything that cannot be POSITIVELY established — the
        client has no ``fetch_object_by_id``, the probe raises, or the object
        is not there (so the question is moot and the caller falls back to
        the vanished-node tolerance). A caller that treated ``None`` as "no
        vector" would let a dead transport skip every node and report a
        partial-but-plausible verdict, the exact lie this scanner has been
        fixed for three times (v0.2.92, v0.2.94, v0.2.96).

        Every determinable answer is a tuple:

        * ``("qwen3_embed", ...)`` — a named-vector object, the slots that
          actually hold a vector;
        * ``("",)`` — a legacy single-UNNAMED-vector object's one vector,
          spelled the same way :func:`_target_vector` spells the slot it
          would query for such a class (the empty string, i.e. "omit the
          kwarg"), so ``target_vector in slots`` answers uniformly;
        * ``()`` — the object is present but carries NO vector in any slot.
        """
        try:
            fetch = self.collection.query.fetch_object_by_id
        except AttributeError:  # client too old to answer — cannot confirm
            return None
        try:
            obj = fetch(node_uuid, include_vector=True)
        except Exception:  # noqa: BLE001 — probe failed, so nothing is confirmed
            return None
        if obj is None:
            return None
        vector = getattr(obj, "vector", None)
        if vector is None:
            return ()
        if isinstance(vector, dict):
            # v0.2.106 field defect: a slot KEY can be present with an EMPTY
            # vector (the REST payload reports every declared named vector for
            # an object that never got one). Counting keys made this probe
            # believe the target slot WAS present, so the vanished-node guard
            # re-raised and ONE such object aborted the whole scan with
            # "nearObject params: vector not found for target: arctic2_embed"
            # (60 shared-KG objects lacked that slot). Only a NON-EMPTY value
            # proves the slot is populated — the same rule
            # `vco_lib.embed_slot_fill.sample_slot_population` applies.
            return tuple(
                str(name) for name, value in vector.items() if value
            )
        # weaviate-client 4.x returns a bare list for a class with one
        # UNNAMED vector — the pseudo-slot spelling, see the docstring.
        return ("",) if vector else ()

    def close(self):
        """Close Weaviate connection"""
        try:
            self.client.close()
        except Exception:  # best-effort teardown: never mask an interrupt
            pass

    def find_duplicates(self) -> List[Dict]:
        """
        Find all potential duplicates in knowledge graph

        Returns:
            List of duplicate groups with metadata
        """
        _progress(f"🔍 Scanning for duplicates (threshold: {self.threshold})")
        _progress(f"   Collection: {COLLECTION_NAME}\n")

        # Get all nodes (first chunks only - they have full metadata)
        # v0.2.46 V46-D: cursor-paginate so collections > 1000 nodes are
        # fully scanned (previously duplicates in nodes 1001+ were
        # silently missed).
        try:
            # Resolve INSIDE the try: a failure here must surface as
            # `scan_error` ("Scan did NOT complete — no verdict"), never as a
            # silent 0-duplicates verdict.
            target_vector = _target_vector(self.collection)
            _progress(
                f"   Vector slot: {target_vector}\n" if target_vector
                else "   Vector slot: (single unnamed vector — legacy class)\n"
            )

            nodes = []
            cursor = None
            PAGE_SIZE = 1000
            chunk_filter = Filter.by_property("chunk_num").equal(1)
            while True:
                if cursor is not None:
                    page = self.collection.query.fetch_objects(
                        filters=chunk_filter,
                        limit=PAGE_SIZE,
                        after=cursor,
                        return_metadata=MetadataQuery(distance=True),
                        return_properties=["title", "file_path", "node_type", "tags"]
                    )
                else:
                    page = self.collection.query.fetch_objects(
                        filters=chunk_filter,
                        limit=PAGE_SIZE,
                        return_metadata=MetadataQuery(distance=True),
                        return_properties=["title", "file_path", "node_type", "tags"]
                    )
                if not page.objects:
                    break
                nodes.extend(page.objects)
                if len(page.objects) < PAGE_SIZE:
                    break
                cursor = page.objects[-1].uuid

            _progress(f"📊 Found {len(nodes)} nodes to analyze\n")

            duplicates = []
            checked_pairs = set()
            skipped_uuids: List[str] = []
            missing_vector_objects: List[Dict] = []

            for i, node in enumerate(nodes):
                if (i + 1) % 10 == 0:
                    _progress(f"   Progress: {i+1}/{len(nodes)} nodes checked")

                # Get node metadata
                node_title = node.properties.get("title", "Unknown")
                node_path = node.properties.get("file_path", "")
                node_uuid = str(node.uuid)

                # Find semantically similar nodes.
                #
                # `target_vector` is passed only when the collection HAS named
                # vectors — a pre-named-vector class has one unnamed vector and
                # rejects the kwarg, so omitting it there is what keeps this
                # backward compatible.
                near_kwargs = dict(
                    near_object=node_uuid,
                    limit=5,
                    return_metadata=MetadataQuery(distance=True),
                    return_properties=["title", "file_path", "node_type"],
                )
                if target_vector:
                    near_kwargs["target_vector"] = target_vector
                try:
                    similar = self.collection.query.near_object(**near_kwargs)
                except Exception:
                    # v0.2.96 field defect: see `nodes_skipped`. A node that
                    # was re-synced since the snapshot no longer exists under
                    # this uuid, and Weaviate reports that as `nearObject
                    # params: vector not found` — the SAME sentence it uses
                    # for "this object has no vector in the slot you named"
                    # (which differs only by a trailing `for target: <slot>`).
                    # So we do not read the message: we ask the collection
                    # whether the object is still there. Keying on the
                    # SEMANTIC rather than on an incidental error string is
                    # the standing rule (KG: a detector keyed on a string in
                    # the thing it inspects dies at that thing's first
                    # refactor).
                    #
                    # v0.2.102 (field defect on v0.2.101, 2026-10-10): the
                    # trailing-target shape — an object that IS present but
                    # carries no vector in the queried slot — used to reach
                    # the same `raise` and abort the WHOLE scan over one
                    # object. It is now distinguished by the same ask-the-
                    # collection probe (`_object_vector_slots`): present and
                    # CONFIRMED short of the target slot → skip THIS object,
                    # count it, and say why (the slots it does carry — see
                    # `objects_missing_vector`). Present WITH the target slot,
                    # or undeterminable (probe failed / client too old) → the
                    # v0.2.96 guards below decide, and a wrong slot / dead
                    # transport stays as loud as it ever was.
                    present_slots = self._object_vector_slots(node_uuid)
                    if (
                        present_slots is not None
                        and target_vector not in present_slots
                    ):
                        missing_vector_objects.append({
                            "uuid": node_uuid,
                            "title": node_title,
                            "path": node_path,
                            "target_vector": target_vector,
                            "has_slots": list(present_slots),
                        })
                        continue
                    # CONFIRMED gone → benign, skip and count it. Anything
                    # else — still present, or the probe itself failed, so we
                    # cannot confirm — re-raises and FAILS the scan, because
                    # a wrong slot / dead transport must stay as loud as it
                    # was before this tolerance existed.
                    if not self._node_is_gone(node_uuid):
                        raise
                    skipped_uuids.append(node_uuid)
                    continue

                for similar_node in similar.objects:
                    similar_uuid = str(similar_node.uuid)

                    # Skip self
                    if similar_uuid == node_uuid:
                        continue

                    # Skip if pair already checked
                    pair_key = tuple(sorted([node_uuid, similar_uuid]))
                    if pair_key in checked_pairs:
                        continue

                    checked_pairs.add(pair_key)

                    # Calculate similarities
                    distance = similar_node.metadata.distance
                    semantic_similarity = 1.0 - distance  # Convert distance to similarity

                    similar_title = similar_node.properties.get("title", "Unknown")
                    title_sim = title_similarity(node_title, similar_title)

                    # Check if this is a potential duplicate
                    if semantic_similarity >= self.threshold or title_sim >= self.threshold:
                        duplicates.append({
                            "node1": {
                                "uuid": node_uuid,
                                "title": node_title,
                                "path": node_path
                            },
                            "node2": {
                                "uuid": similar_uuid,
                                "title": similar_title,
                                "path": similar_node.properties.get("file_path", "")
                            },
                            "semantic_similarity": semantic_similarity,
                            "title_similarity": title_sim,
                            "confidence": max(semantic_similarity, title_sim)
                        })

            # v0.2.96: account for the skips BEFORE declaring the scan
            # complete. Two outcomes, never a silent one.
            # v0.2.102: objects lacking the target vector join the accounting
            # — they are skips too, and every skip is a node whose duplicates
            # were never looked for.
            self.nodes_skipped = len(skipped_uuids)
            self.objects_missing_vector = tuple(missing_vector_objects)
            total_skipped = self.nodes_skipped + len(missing_vector_objects)
            if nodes and total_skipped == len(nodes):
                # Nothing was compared at all. That is not a partial verdict,
                # it is the absence of one — treat it exactly like a query
                # failure so `main` exits non-zero and prints "no verdict".
                raise RuntimeError(
                    f"all {len(nodes)} nodes were skipped between the "
                    f"snapshot and their comparison ({self.nodes_skipped} "
                    "disappeared — re-synced under new uuids; "
                    f"{len(missing_vector_objects)} lack the target vector "
                    f"{target_vector!r}), so nothing was compared. The "
                    "collection is being rewritten wholesale (a re-embed or "
                    "a full kg-sync) or was embedded under a different "
                    "profile; re-run this scan once writes settle."
                )
            if self.nodes_skipped:
                _progress(
                    f"⚠️  PARTIAL scan: {self.nodes_skipped} of {len(nodes)} "
                    "nodes were re-synced while the scan ran and were not "
                    "compared. Any duplicate involving them is NOT in this "
                    "verdict — re-run when writes settle."
                )
            if missing_vector_objects:
                # Skip-and-report per object: the count, the TITLES, and the
                # WHY — which slots each object does carry, so the operator
                # can tell a profile switch from a dead-backend write without
                # re-probing by hand. See `objects_missing_vector` for the
                # two known code paths that produce such objects.
                titles = ", ".join(
                    f"{o['title']!r} (has: "
                    f"{', '.join(o['has_slots']) or 'no vector at all'})"
                    for o in missing_vector_objects
                )
                _progress(
                    f"⚠️  PARTIAL scan: {len(missing_vector_objects)} of "
                    f"{len(nodes)} objects lack the target vector "
                    f"{target_vector!r} and were not compared: {titles}. "
                    "Such objects were written by an older sync whose active "
                    "backend failed (only a fallback slot landed), or while "
                    "a different embedding profile was active — they are "
                    "invisible to every query on this slot until the next "
                    "whole-tree `kg-sync --all` re-embeds them. Any duplicate "
                    "involving them is NOT in this verdict."
                )

            _progress("\n✅ Analysis complete\n")
            return duplicates

        except Exception as e:
            self.scan_error = str(e)
            _progress(f"❌ Error during duplicate detection: {e}")
            import traceback
            traceback.print_exc()
            return []

    def generate_report(self, duplicates: List[Dict], output_file: Path):
        """Generate markdown report of duplicates"""
        if not duplicates:
            print("✅ No duplicates found!")
            return

        # Sort by confidence (highest first)
        duplicates.sort(key=lambda x: x["confidence"], reverse=True)

        report_lines = [
            "# Knowledge Graph Duplicate Detection Report",
            f"\n**Generated**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"**Threshold**: {self.threshold}",
            f"**Total Duplicates Found**: {len(duplicates)}\n",
        ]
        # v0.2.96: a PARTIAL scan says so in the artefact a human reads later,
        # not only in the terminal line that scrolled past.
        if self.nodes_skipped:
            report_lines.append(
                f"> ⚠️ **PARTIAL SCAN** — {self.nodes_skipped} node(s) were "
                "re-synced while the scan ran and were never compared. "
                "Duplicates involving them are NOT listed below. Re-run "
                "`.claude/scripts/kg-duplicates` when knowledge writes have "
                "settled for a complete verdict.\n"
            )
        # v0.2.102: objects lacking the target vector, same contract.
        if self.objects_missing_vector:
            titles = ", ".join(
                repr(o["title"]) for o in self.objects_missing_vector
            )
            report_lines.append(
                f"> ⚠️ **PARTIAL SCAN** — {len(self.objects_missing_vector)} "
                "object(s) carry no vector in the slot this scan queries and "
                f"were never compared ({titles}). They were written by an "
                "older sync whose active backend failed (only a fallback slot "
                "landed), or while a different embedding profile was active — "
                "the next whole-tree `kg-sync --all` re-embeds them; re-run "
                "the scan after it for a complete verdict.\n"
            )
        report_lines.extend([
            "---\n",
            "## Potential Duplicates\n"
        ])

        for i, dup in enumerate(duplicates, 1):
            confidence_pct = dup["confidence"] * 100
            semantic_pct = dup["semantic_similarity"] * 100
            title_pct = dup["title_similarity"] * 100

            report_lines.extend([
                f"### {i}. Duplicate Pair (Confidence: {confidence_pct:.1f}%)\n",
                f"**Node 1**: [{dup['node1']['title']}]({dup['node1']['path']})",
                f"**Node 2**: [{dup['node2']['title']}]({dup['node2']['path']})\n",
                "**Similarities**:",
                f"- Semantic: {semantic_pct:.1f}%",
                f"- Title: {title_pct:.1f}%\n",
                "**Recommendation**:",
                ""
            ])

            # Provide recommendation based on confidence
            if dup["confidence"] >= 0.98:
                report_lines.append("⚠️ **HIGH CONFIDENCE DUPLICATE** - Likely the same content, consider merging")
            elif dup["confidence"] >= 0.95:
                report_lines.append("⚠️ **PROBABLE DUPLICATE** - Review content, may need merging")
            elif dup["confidence"] >= 0.90:
                report_lines.append("ℹ️ **SIMILAR CONTENT** - May be related but distinct, review for consolidation")
            else:
                report_lines.append("ℹ️ **RELATED CONTENT** - Likely distinct but related topics")

            report_lines.append("\n---\n")

        # Add action items
        report_lines.extend([
            "\n## Action Items\n",
            "1. Review high-confidence duplicates (≥98%) first",
            "2. For each duplicate pair:",
            "   - Compare content in detail",
            "   - Decide: Merge, keep both, or update links",
            "3. If merging:",
            "   - Consolidate content in newer/better file",
            "   - Add `owl:sameAs` link in frontmatter (RDF pattern)",
            "   - Update all WikiLinks to point to canonical version",
            "   - Archive or delete duplicate",
            "4. Re-run detection after cleanup\n"
        ])

        # Write report
        output_file.write_text('\n'.join(report_lines), encoding="utf-8")
        print(f"📝 Report written to: {output_file}")


def main():
    """Main entry point"""
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(description="Detect duplicate knowledge graph nodes")
    parser.add_argument("--threshold", type=float, default=DEFAULT_SIMILARITY_THRESHOLD,
                       help="Similarity threshold (0.0-1.0)")
    parser.add_argument("--output", type=str, default=".claude/logs/duplicates_report.md",
                       help="Output report file")
    # v0.2.20 (Stream 2 follow-up, 2026-05-19): --json emits the duplicate
    # pairs as a single JSON document on stdout INSTEAD of the markdown
    # report. Used by the launcher's orchestrator_core::kg_check_duplicates
    # Tauri command (parses pairs into a modal).
    #
    # v0.2.92: this comment used to claim --json "stays mutually-exclusive
    # with the human-readable summary print to keep stdout machine-parsable".
    # It was not true — `find_duplicates()` runs BEFORE this branch and printed
    # its banner/progress/error lines to stdout on every run. The property is
    # now ENFORCED rather than asserted: all such lines go through `_progress`,
    # which switches to stderr as soon as `--json` is parsed.
    parser.add_argument("--json", action="store_true",
                       help="Emit duplicate pairs as JSON on stdout (machine-readable)")

    args = parser.parse_args()

    # v0.2.92: flip the progress stream BEFORE anything runs. `--json` makes
    # stdout a document, so every human-facing line this module emits must go
    # to stderr from here on — including `find_duplicates`'s scan banner and
    # its error branch, which used to land on stdout and were salvaged over by
    # the launcher's `stdout.find('{')`.
    global _PROGRESS_TO_STDERR
    _PROGRESS_TO_STDERR = bool(args.json)

    detector = DuplicateDetector(similarity_threshold=args.threshold)

    try:
        duplicates = detector.find_duplicates()

        if args.json:
            # Machine-readable mode: ONLY the JSON document on stdout.
            # Threshold is echoed back so the caller can verify the run
            # used the requested value (defense-in-depth for argument
            # passing through bash wrappers).
            payload = {
                "threshold": args.threshold,
                "count": len(duplicates),
                "pairs": duplicates,
                # v0.2.96: non-zero means the scan COMPLETED but did not
                # compare everything (nodes re-synced under it). The machine
                # consumer needs the same distinction the human one gets:
                # "0 pairs" and "0 pairs, 12 nodes never looked at" are not
                # the same verdict.
                "nodes_skipped": detector.nodes_skipped,
                # v0.2.102: the per-object skip-and-report list for objects
                # present but short of the target vector — count, titles and
                # the slots each DOES carry (the WHY), so a consumer can tell
                # a profile switch from a dead-backend write.
                "objects_missing_vector": list(detector.objects_missing_vector),
            }
            json.dump(payload, sys.stdout)
            sys.stdout.write("\n")
            # Non-zero when the scan could not complete. The launcher checks
            # the exit status BEFORE parsing, so this is what stops an empty
            # `pairs` list from rendering as "0 duplicates" after a failure.
            return 1 if detector.scan_error else 0

        if duplicates:
            output_path = PROJECT_ROOT / args.output
            output_path.parent.mkdir(parents=True, exist_ok=True)
            detector.generate_report(duplicates, output_path)

            print("\n📊 Summary:")
            print(f"   Total duplicates: {len(duplicates)}")
            high_confidence = sum(1 for d in duplicates if d["confidence"] >= 0.98)
            print(f"   High confidence (≥98%): {high_confidence}")
            print(f"   Probable (≥95%): {sum(1 for d in duplicates if 0.95 <= d['confidence'] < 0.98)}")
            if detector.nodes_skipped:
                print(
                    f"⚠️  PARTIAL: {detector.nodes_skipped} node(s) re-synced "
                    "mid-scan were never compared — this count is a floor."
                )
            if detector.objects_missing_vector:
                titles = ", ".join(
                    repr(o["title"]) for o in detector.objects_missing_vector
                )
                print(
                    f"⚠️  PARTIAL: {len(detector.objects_missing_vector)} "
                    "object(s) lack the target vector and were never "
                    f"compared ({titles}) — this count is a floor."
                )
            print(f"\n💡 Next: Review {output_path}")
        elif detector.scan_error:
            # NOT "clean". The scan did not finish, so there is no verdict to
            # report — saying otherwise is the same lie the JSON branch above
            # stopped telling.
            print("⚠️  Scan did NOT complete — no verdict. See the error above.")
        elif detector.nodes_skipped or detector.objects_missing_vector:
            # v0.2.96: NOT "clean". Every node the scan never compared is a
            # node whose duplicates were never looked for, and the hook's
            # report grep keys on ⚠️, so this reaches the reader exactly where
            # the false "clean" used to. v0.2.102: objects short of the
            # target vector are the same class of skip.
            parts = []
            if detector.nodes_skipped:
                parts.append(
                    f"{detector.nodes_skipped} node(s) were re-synced "
                    "mid-scan"
                )
            if detector.objects_missing_vector:
                titles = ", ".join(
                    repr(o["title"]) for o in detector.objects_missing_vector
                )
                parts.append(
                    f"{len(detector.objects_missing_vector)} object(s) lack "
                    f"the target vector ({titles})"
                )
            print(
                "⚠️  PARTIAL verdict: no duplicates among the nodes compared, "
                "but " + " and ".join(parts) + " and were never compared. "
                "Re-run once knowledge writes settle (and re-embed the "
                "objects named above, e.g. via kg-sync, if they persist)."
            )
        else:
            print("✅ No duplicates detected - knowledge graph is clean!")

        return 1 if detector.scan_error else 0

    finally:
        detector.close()


if __name__ == "__main__":
    # v0.2.105: console-safe output on a Windows cp1252/OEM reader - the ONE
    # home is vco_lib.console_text.
    from vco_lib.console_text import harden_stdio
    harden_stdio()
    raise SystemExit(main())
