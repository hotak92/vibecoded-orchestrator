# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Revision-gated code-graph resync trigger (v0.2.72 P7).

Background
----------
P3 (model-aware chunking, ``templates/scripts/analyze_code_graph.py``) changed
how over-budget Function/Class entities are embedded: instead of truncating the
tail, they are now split into N chunks (``chunk_num``/``total_chunks``). That
invalidates the existing single-object embeddings of the ~7-9% of entities that
were over budget — their on-disk body text is unchanged, so the analyzer's
per-object content-hash tombstone-skip would skip them forever and they'd never
gain their chunks.

The analyzer stamps a per-object ``embed_revision`` property equal to
``CODEGRAPH_EMBED_REVISION``. On the next analyze it FORCES a re-embed of any
row whose stored ``embed_revision`` differs (or is NULL) — bypassing the
content-hash skip for exactly the stale rows, leaving everything already at the
current revision untouched.

This module is the *trigger* side: it kicks off a BACKGROUND, per-project,
resumable re-analyze so the revision-gated resync actually runs after an
``install.py --update`` — WITHOUT blocking the update. The heavy lifting (the
gate itself) lives in the analyzer; this module only decides *whether* and *how*
to launch it, and degrades gracefully when the code-embed service is down.

Design invariants (project rules)
---------------------------------
* **No global/process timeout.** A slow machine must be able to finish. The
  analyzer's per-embed-request guard (``VCT_EMBED_REQUEST_TIMEOUT_SECS``) is the
  correct granularity for catching a wedged embedder; we never impose a
  wall-clock deadline on the whole resync.
* **Background + non-blocking.** We ``Popen`` the analyzer detached and return
  immediately. The caller (``install.py --update``) does not wait on it.
* **Degrade, don't fail.** If the code-embed service (:11440) is unreachable,
  we DO NOT launch (a re-embed would fail per-object) — instead we return a
  ``deferred`` status and hand the caller a :class:`DeferralEntry` so the user
  is told to re-run once the service is up. The update itself still succeeds.
  v0.2.96 (WP-3): a service that is LIVE but built from STALE source gets the
  same refusal with different text (rebuild the image FIRST) — embedding
  through it silently truncates — and the verdict is enforced inside the
  driver (:func:`run_resync_and_verify`) so no entry path can bypass it.
* **Resumable + idempotent.** Because the gate is per-object, an interrupted
  resync continues on the next run; re-running after completion is a cheap
  no-op (every row already at the current revision → all skip). v0.2.73:
  "the next run" is now guaranteed to exist — the R-6 owed-probe re-triggers
  on every ``--update`` while stale rows remain, and the R-7 driver verifies
  convergence post-walk, recording a ONE-TIME ``UPDATE_DEFERRED.md`` entry
  when rows stay stale (pre-fix, a walk that died mid-run left no record
  anywhere — runtime-proven on 2026-07-02).
* **Surface, never silence.** Soft-fail always leaves a signal: children log
  to ``<vct_root_dir>/logs/`` (R-5), unverified convergence defers (R-7),
  and the pending ledger entry survives foreign writers' rebuilds (A-2) —
  it clears ONLY on a positive zero-stale probe.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

# v0.2.94: THE resolver for "which interpreter can run our own code". A hard
# import, never a guarded one — `vco_lib` importing `vco_lib` is the definition
# of a healthy install, and a fallback here would re-create the exact silent
# degrade this module was fixed to stop doing.
from vco_lib import python_exe as _python_exe
from vco_lib.service_probe_http import open_url
from vco_lib.env_values import env_float

# v0.2.96 (WP-3): the image-freshness verdict tokens this module's gates
# branch on. Same hard-import rule as `python_exe` above — a second copy of
# the token strings would be a mirror free to drift from `code_embed_image`'s
# contract.
from vco_lib.code_embed_image import CURRENT as _CURRENT_VERDICT
from vco_lib.code_embed_image import STALE as _STALE_VERDICT
from vco_lib.code_embed_image import UNKNOWN as _UNKNOWN_VERDICT

if TYPE_CHECKING:  # real type for annotations; runtime import is the guarded one below
    from vco_lib.deferral_report import DeferralEntry as _DeferralEntryT

try:  # DeferralEntry is optional at import time (unit tests may not need it)
    from vco_lib.deferral_report import DeferralEntry
except Exception:  # noqa: BLE001 — keep the module importable in isolation
    DeferralEntry = None  # type: ignore[assignment,misc]


logger = logging.getLogger(__name__)

DEFAULT_CODE_EMBED_PORT = 11440
_CONDITION_ID = "codegraph_embed_resync_pending"

#: v0.2.103 (R12-F4): the provable-orphan flavour's OWN condition id. Classed
#: ``action_required`` in ``vco_lib/deferral_conditions.toml`` — only the
#: manual consented cleanup the entry prints clears it (v0.2.105: the
#: TARGETED ``--prune-orphan-interactions`` pass, never a ``--prune-stale``
#: walk — that form deleted enabled extra folders' rows, the 2026-10-29
#: incident), so the WP-H retry dispatcher must never select it.
_ORPHAN_CONDITION_ID = "codegraph_orphan_interactions_pending"

# Hygiene (v0.2.75): keep the Popen handles of deliberately-DETACHED children
# alive for the parent's lifetime. The children (resync driver, prune,
# metadata backfill, code-summary rider) are meant to outlive install.py —
# nobody waits on them — but dropping the handle lets CPython's Popen.__del__
# fire on GC and print "ResourceWarning: subprocess NNN is still running"
# (+ tracemalloc advice) into the user's update output. Live-observed 4x on
# the 2026-07-07 dogfood update. Holding the reference suppresses the
# destructor for the process lifetime; the OS reparents the children on
# parent exit as designed. Do NOT replace this with warning suppression —
# the warning is correct for genuinely-forgotten children.
_DETACHED_CHILDREN: list = []


def _truthy_env(name: str) -> bool:
    """True iff env var ``name`` holds a truthy token.

    Same token set the shell hooks and the RL client use ("true"/"1"/"yes"/"on",
    case-insensitive) so an operator who sets ``VCT_RESYNC_SPAWN_DISABLED=true``
    in ``.claude/env`` gets the same answer everywhere.
    """
    return (os.environ.get(name) or "").strip().lower() in ("true", "1", "yes", "on")

# ── R-6 (v0.2.73): owed-work probe ───────────────────────────────────────────
#
# Fallback embedding revision when the analyzer source cannot be parsed.
# MUST MATCH templates/scripts/analyze_code_graph.py::CODEGRAPH_EMBED_REVISION
# (the primary source — `_resolve_embed_revision` regex-parses it from the
# resolved analyzer file so the two can't silently drift on a normal install;
# this constant only covers a missing/unreadable analyzer).
_FALLBACK_EMBED_REVISION = 2

_EMBED_REVISION_RE = re.compile(
    r"^CODEGRAPH_EMBED_REVISION\s*:\s*int\s*=\s*(\d+)", re.MULTILINE
)

# Collections the owed-probe (and the post-walk verifier) count. MUST MATCH
# the analyzer's `_build_stale_file_set` probe scope (the file-anchored
# collections a re-walk can actually converge). CodeAPI/CodeInteraction carry
# no file_path and are deliberately excluded — counting rows the walk cannot
# reach would make the owed state permanently un-clearable (C-3 interlock
# warning).
_RESYNC_PROBE_BASES: tuple = ("CodeModule", "CodeClass", "CodeFunction")

# Per-base source-path property. MUST MATCH the analyzer's storage shape
# (CodeModule keys on `path`; Function/Class on `file_path`) — the same map the
# analyzer's `_build_stale_file_set` probe uses. Used by the R3 reachability
# filter to read each stale row's stored path.
_PROBE_PATH_PROP: dict = {
    "CodeModule": "path",
    "CodeClass": "file_path",
    "CodeFunction": "file_path",
}


# v0.2.75 (P1b-1): the reachability rule, the ignore-set and the whole
# owed/not-owed/purgeable decision now live in ONE shared home —
# ``vco_lib.codegraph_row_classify`` — consumed here by import and mirrored
# byte-identically inside the analyzer template (which cannot import vco_lib
# at user sites); ``tests/test_codegraph_row_classify_parity.py`` locks the
# mirror. The pre-v0.2.75 module-local names below are kept as aliases for
# existing importers (tests, downstream scripts).
from vco_lib.codegraph_row_classify import (  # noqa: E402 — grouped with the notes above
    CODEGRAPH_IGNORE_PARTS,
    CODEGRAPH_SKIP_SUFFIXES,
    TRANSIENT_STATE_MARKER as _SHARED_TRANSIENT_STATE_MARKER,
    classify_row,
    is_deleted_primary_row,
    path_is_ignored,
    path_reachable_on_disk,
    source_is_owned,
)

# v0.2.91 (Decision #21): the CLI entry points below (--prune-ignored,
# --run-resync, --backfill-metadata) each called `logging.basicConfig`
# directly with a hardcoded INFO level, ignoring the global VCO_LOG_LEVEL
# pref. Route them through the ONE shared helper instead.
from vco_lib.log_setup import configure_logging  # noqa: E402 — grouped with the notes above
# v0.2.107 (CG-2): the ONE whole-class listing (cursor from the nil uuid; a
# 0-row pass is checked against the class count, never read as "empty").
from vco_lib.codegraph_cursor import iter_class as _iter_class  # noqa: E402
from vco_lib import codegraph_revision_heal as _revheal  # noqa: E402

# v0.2.82 (WP-2 task 3): the resync's "owed work" staleness + the convergence
# report's embed-vs-stamp split delegate to the ONE pure guards module, so the
# resync count can never drift from what the analyzer's re-walk actually does.
# ``codegraph_row_classify.classify_row`` (imported above) is a DIFFERENT,
# reachability-aware classifier — the guards helpers are imported under
# namespaced aliases to keep the two unmistakably separate.
from vco_lib.codegraph_guards import (  # noqa: E402 — grouped with the notes above
    classify_stale_kind as _guards_classify_stale_kind,
    is_row_revision_stale as _guards_is_row_revision_stale,
    slot_vector_present as _slot_vector_present,
)

from vco_lib.kg_vector_slot import collection_vector_slots as _collection_vector_slots  # noqa: E402
from vco_lib import codegraph_one_time_audits as _audits  # noqa: E402
# v0.2.103 (defect 6): the backfill ensures its target properties through the
# ONE property-spec home BEFORE it probes/patches them (the analyzer walk it
# races used to be the only ensure home — first run after a property shipped
# always warned and backfilled nothing).
from vco_lib.codegraph_schema import (  # noqa: E402 — grouped with the notes above
    CodegraphPropertyEnsureError as _PropertyEnsureError,
    ensure_codegraph_file_path as _ensure_file_path_props,
    ensure_codegraph_properties as _ensure_spec_props,
)

#: Backwards-compat alias (pre-v0.2.75 module-local name).
_path_reachable_on_disk = path_reachable_on_disk

# v0.2.105 fix round: "did the analyzer actually analyze anything?" lives in
# ONE home shared with ``vco_lib.codegraph_extras_refresh.run_analyzer`` (the
# runner the HEAD catch-up and the extras refresh use) — the soft-skip marker,
# the bounded log-window reader and the predicate. Aliased to the module-local
# names the driver body uses.
from vco_lib.codegraph_analyzer_outcome import (  # noqa: E402 — grouped with the notes above
    log_says_analysis_skipped as _log_says_analysis_skipped,
    read_log_window as _read_log_window,
)


def primary_sources_for(repo_root: "Optional[Path]") -> "Optional[set]":
    """The primary repo root's POSIX forms (raw + resolved), or ``None``.

    Rows are stamped ``project_source = source_root.as_posix()`` (the
    UNRESOLVED form), so B1 tenant scoping must accept BOTH forms to tolerate
    symlink/realpath differences. ``None`` (no root, or neither form resolvable)
    means "tenancy cannot be judged" — every consumer treats that
    conservatively: the owed probe stops scoping, the reconcile deletes nothing.

    ONE home (v0.2.91 / WP-C): the owed probe (:func:`count_stale_rows`), the
    convergence report (:func:`classify_stale_kinds`) and the analyzer's
    entity-reconcile call all derive the set here, so they cannot drift.
    """
    if repo_root is None:
        return None
    sources: set = set()
    try:
        sources.add(Path(repo_root).as_posix())
    except Exception:  # noqa: BLE001
        pass
    try:
        sources.add(Path(repo_root).resolve().as_posix())
    except Exception:  # noqa: BLE001
        pass
    return sources or None


def _make_reachability_filter(repo_root: Optional[Path]):
    """Return a memoized ``(rel_path: str) -> bool`` reachability predicate, or
    ``None`` when ``repo_root`` is not provided (R3 disabled → count all stale).

    The on-disk result for each distinct path is cached for the whole probe run
    (the Function collection repeats one ``file_path`` across every function in
    a file — one syscall per unique path, not per row). This is the "on-disk
    file set cached once per run" the R3 bound calls for; membership is resolved
    lazily via per-path existence checks so we never pay a full-tree walk.
    """
    if repo_root is None:
        return None
    cache: dict = {}

    def _reachable(rel_path: str) -> bool:
        key = rel_path or ""
        hit = cache.get(key)
        if hit is None:
            hit = _path_reachable_on_disk(key, repo_root)
            cache[key] = hit
        return hit

    return _reachable


def _resolve_embed_revision(analyzer_path: Optional[Path]) -> int:
    """Parse ``CODEGRAPH_EMBED_REVISION`` out of the analyzer source.

    The constant lives in the analyzer script (a template, not an importable
    module — importing it would execute heavy top-level code). A regex parse
    of the resolved file keeps this module in lock-step with whatever
    revision the spawned walk will actually stamp. Falls back to
    ``_FALLBACK_EMBED_REVISION`` when the file is missing/unreadable or the
    anchor line changed shape (conservative: a wrong-but-stale revision makes
    the probe report MORE stale rows, never fewer → never a wrong skip).
    """
    if analyzer_path is None:
        return _FALLBACK_EMBED_REVISION
    try:
        text = Path(analyzer_path).read_text(encoding="utf-8", errors="replace")
        m = _EMBED_REVISION_RE.search(text)
        if m:
            return int(m.group(1))
    except Exception as exc:  # noqa: BLE001 — parse failure → fallback
        logger.warning("codegraph resync: cannot parse embed revision: %s", exc)
    return _FALLBACK_EMBED_REVISION

# ── F9 (pre-gate audit): one-time prune of already-indexed ignore-set rows ──
#
# The P5 walker/dispatch exclusions stop NEW `.wt/` + vendor-bundle rows, but
# rows indexed BEFORE those exclusions shipped still pollute live collections
# (live-confirmed: worktree copies of tests injecting as retrieval context).
# The prune below deletes rows whose stored path falls in the CURRENT ignore
# set. This is DERIVED, regenerable data (the analyzer re-creates any row that
# genuinely belongs), so auto-applying is safe per the v0.2.60 regenerated-data
# precedent — counts are logged, everything soft-fails.

_CODEGRAPH_BASES: tuple = (
    "CodeFunction", "CodeClass", "CodeModule", "CodeAPI", "CodeInteraction",
)

# Path-part ignore set + filename skip suffixes: v0.2.75 (P1b-2) — now the
# ONE derived set shared with the analyzer's walk table
# (`_ALL_IGNORE_PARTS`) via `vco_lib.codegraph_row_classify` (value-parity
# locked by tests/test_codegraph_row_classify_parity.py). This adds the
# previously missing language-extras (`target`/`coverage`/`obj`/`bin`/
# `.gradle`/`.vs`/`.bundle`) so a stale row under e.g. `target/` no longer
# survives the prune while being unreachable by any walk (an immortal
# convergence loop pre-v0.2.75). `.claude` is added only when the caller
# says index_dot_claude=False for the project (the orchestrator root indexes
# .claude/ as first-party source — never prune it there). The pre-v0.2.75
# module-local names are kept as aliases for existing importers.
_PRUNE_IGNORE_PARTS: frozenset = CODEGRAPH_IGNORE_PARTS
_PRUNE_SKIP_SUFFIXES: tuple = CODEGRAPH_SKIP_SUFFIXES

# Per-base property carrying the source path. MUST MATCH the analyzer's
# storage shape (CodeModule keys on `path`; the rest on `file_path`).
_PRUNE_PATH_PROP: dict = {
    "CodeModule": "path",
}


def _collection_prefix(project_name: str) -> Optional[str]:
    """Project name → Weaviate class prefix, via the ENDORSED vco_lib wrapper
    (``codegraph_naming.sanitize_collection_prefix`` → SSOT
    ``canonical_class_prefix``). No 5th sanitizer copy here —
    tests/test_canonical_class_prefix_parity.py guards against that.

    Returns ``None`` when the wrapper is unimportable or the name is unusable
    — the caller then does NOTHING (conservative default: never guess a
    prefix and delete from the wrong collections).
    """
    try:
        from vco_lib.codegraph_naming import (
            sanitize_collection_prefix as _sanitize,
        )
    except Exception as exc:  # noqa: BLE001 — script-mode / partial install
        logger.warning("codegraph prune: prefix resolver unavailable: %s", exc)
        return None
    try:
        prefix = _sanitize(project_name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("codegraph prune: cannot derive prefix: %s", exc)
        return None
    return prefix or None


def _build_client(weaviate_url: Optional[str] = None,
                  grpc_port: Optional[int] = None):
    """Build a Weaviate client from url/env/defaults; ``None`` on failure.

    One home for the connection recipe (extracted from ``prune_ignored_rows``
    when ``count_stale_rows`` became the second caller). The caller owns
    closing the returned client.

    v0.2.102 W4-E: routes through ``weaviate_helpers.connect_v4`` (the ONE
    factory) instead of a hand-rolled ``connect_to_custom`` — the hand-rolled
    call did not skip the client's init checks, so every resync connect made
    a GET to pypi.org for the client's own version check.
    """
    try:
        from vco_lib.weaviate_helpers import connect_v4, weaviate_url_default
        return connect_v4(
            weaviate_url or weaviate_url_default(), grpc_port=grpc_port
        )
    except Exception as exc:  # noqa: BLE001 — no Weaviate → caller degrades
        logger.warning("codegraph resync: Weaviate unavailable: %s", exc)
        return None


@contextlib.contextmanager
def _probe_client(client, weaviate_url: Optional[str], grpc_port: Optional[int]):
    """Borrow the caller's Weaviate client, or build one and close it after.

    ONE home for the dance every row probe in this module repeated verbatim
    (8 call sites before v0.2.96): an INJECTED client belongs to the caller
    and must survive the call, a BUILT one must be closed even when the body
    raises, and a close that fails must never surface (the probe's answer is
    already computed by then).

    Yields ``None`` when no client could be built. Each caller keeps its own
    "could not look" value — ``None`` for the tri-state probes, an empty
    ``counts`` dict for the mutating passes — because that difference is
    POLICY and belongs at the call site; only the mechanics live here.
    """
    own = client is None
    if own:
        client = _build_client(weaviate_url, grpc_port)
    try:
        yield client
    finally:
        if own and client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 — teardown never changes an answer
                pass


#: :func:`_open_collection` outcomes. Three, because the callers answer them
#: differently and conflating any two has been a defect here before: an ABSENT
#: collection is a positive zero (nothing stored yet), while an ERROR is
#: undeterminable and must never be counted as "nothing owed".
_COLL_OK = "ok"
_COLL_ABSENT = "absent"
_COLL_ERROR = "error"


def _open_collection(client, coll_name: str, context: str) -> "tuple[Any, str]":
    """Open one code-graph collection: ``(collection|None, status)``.

    The collection is typed ``Any`` because it is: the weaviate client this
    module talks to is untyped here (imported lazily, no stubs), and the
    status token — never the object's truthiness — is what every caller
    branches on.

    ONE home for the existence guard + ``get`` + soft-fail the row probes
    share. ``context`` names the caller in the warning so a log line still
    says which pass could not open what.

    The ``hasattr`` guard is load-bearing: ``collections.exists`` is absent on
    some client versions and on the fakes the suite injects, and calling
    ``get`` on a missing class raises inside the ITERATOR rather than here.
    """
    try:
        if (
            hasattr(client.collections, "exists")
            and not client.collections.exists(coll_name)
        ):
            return None, _COLL_ABSENT
        return client.collections.get(coll_name), _COLL_OK
    except Exception as exc:  # noqa: BLE001 — undeterminable, never a crash
        logger.warning("codegraph %s: cannot open %s: %s", context, coll_name, exc)
        return None, _COLL_ERROR


# v0.2.75 (P1b): the ignored-path predicate moved to the shared classifier
# module (one home). Alias keeps the pre-v0.2.75 module-local name working
# for existing importers.
_path_is_ignored = path_is_ignored


def prune_ignored_rows(
    project_name: str,
    *,
    client=None,
    index_dot_claude: bool = True,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> dict:
    """Delete code-graph rows whose stored path is in the CURRENT ignore set.

    Scoped STRICTLY to the project's own collections (``<Prefix>_CodeFunction``
    etc. — the per-project prefix is the tenant boundary). Returns a
    ``{collection_name: deleted_count}`` dict; every per-collection failure is
    logged and skipped (soft-fail — a prune failure must never fail the caller).

    ``client`` may be injected (tests); otherwise a connection is built from
    ``weaviate_url`` / ``$WEAVIATE_URL`` / localhost:8081 and closed on exit.
    Thin wrapper over :func:`prune_ignored_rows_report` (which also reports
    failures/completeness for the one-time audit ledger).
    """
    return prune_ignored_rows_report(
        project_name, client=client, index_dot_claude=index_dot_claude,
        weaviate_url=weaviate_url, grpc_port=grpc_port,
    )["counts"]


def ignore_set_key(index_dot_claude: bool) -> str:
    """The one-time ignored-path purge's ledger key (W1-C S5): a fingerprint of
    the CURRENT ignore set (path parts + skip suffixes) plus the project's
    ``index_dot_claude`` choice. A change to either makes the purge owed again —
    rows of a newly-ignored directory are exactly as unreachable as the old ones.
    """
    from vco_lib.hashing import sha256_text

    payload = "|".join(sorted(CODEGRAPH_IGNORE_PARTS)) + "#" + "|".join(
        sorted(CODEGRAPH_SKIP_SUFFIXES)
    )
    return f"{sha256_text(payload)[:16]}:dotclaude={int(bool(index_dot_claude))}"


def prune_ignored_rows_report(
    project_name: str,
    *,
    client=None,
    repo_root: "Optional[str]" = None,
    index_dot_claude: bool = True,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> dict:
    """The ignore-set purge, with an honest report:
    ``{"counts": {coll: deleted}, "failures": N, "complete": bool}``.

    v0.2.102 (W1-C S5): the per-row decision is
    ``codegraph_row_classify.path_is_ignored``, the same predicate the walk and
    the classifier use. The delete goes through the ONE tokenization-safe
    primitive, :func:`delete_file_rows_exact`: the raw stored path is read
    back, the predicate is applied in Python, and ``delete_by_id`` runs only
    on confirmed matches. A sibling whose path merely shares a token with an
    ignored directory (``lib/my_vendor_tools/x.py`` next to ``vendor/``) is
    never touched. Before .102 the purge collected UUIDs the same way but
    deleted them through ``delete_many``, and its failures were invisible.

    ``repo_root``: the project folder, for rows that name no source.

    ``complete`` is False when the prefix, client or any collection could not
    be read. ``failures`` counts per-row delete failures, plus one per
    collection whose scan raised. The one-time ledger is recorded only when
    ``complete`` is True and ``failures`` is 0. Resumable: a re-run finds only
    the rows still present.
    """
    report: dict = {"counts": {}, "failures": 0, "complete": False}
    if not project_name:
        return report
    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return report
        prefix = _collection_prefix(project_name)
        if prefix is None:
            # Conservative default: no positive prefix confirmation → do
            # nothing rather than guess a delete target.
            return report
        complete = True

        def _ignored(raw_path, props):
            # Each row under the rules of the folder it came from; what its
            # .vcoignore brings back is not "ignored".
            return _path_is_ignored(
                raw_path, index_dot_claude=index_dot_claude,
                root=str(props.get("project_source") or "") or repo_root)

        for base in _CODEGRAPH_BASES:
            coll_name = f"{prefix}_{base}"
            coll, status = _open_collection(client, coll_name, "prune")
            if status == _COLL_ABSENT:
                continue  # nothing stored
            if status != _COLL_OK:
                complete = False
                continue  # error: already logged
            try:
                deleted, failures = delete_file_rows_exact(
                    coll, _PRUNE_PATH_PROP.get(base, "file_path"), _ignored,
                    extra_props=["project_source"], log_prefix="ignore-set purge",
                    note_left_out=True,
                )
            except Exception as exc:  # noqa: BLE001 — per-collection soft-fail
                logger.warning("codegraph prune: %s failed: %s", coll_name, exc)
                report["failures"] += 1
                complete = False
                continue
            if deleted:
                logger.info(
                    "codegraph prune: %s — deleted %d ignore-set row(s)",
                    coll_name, deleted,
                )
            report["counts"][coll_name] = deleted
            report["failures"] += failures
        report["complete"] = complete
        return report


#: Exact substring identifying orchestrator transient-scratch rows — the
#: value now lives in ``vco_lib.codegraph_row_classify.TRANSIENT_STATE_MARKER``
#: (MUST match ``migrations/codegraph_collection/6_to_7.py::_TRANSIENT_MARKER``).
#: Alias keeps the pre-v0.2.75 module-local name for existing importers.
_TRANSIENT_STATE_MARKER = _SHARED_TRANSIENT_STATE_MARKER


# ---------------------------------------------------------------------------
# v0.2.74 (R3 / D1 orphan-clear): the ONE safe file-row delete primitive.
# v0.2.91 (WP-C): MOVED here from templates/scripts/analyze_code_graph.py so the
# per-file entity reconcile below and the analyzer's four delete call sites share
# ONE deleter. The analyzer keeps ``_delete_file_rows_exact`` as a module-level
# alias of this function, so every existing call site (and every test that
# monkeypatches that name) is unchanged.
#
# `file_path` (CodeFunction/CodeClass) and `path` (CodeModule) are TEXT with
# DEFAULT (word) tokenization. A Weaviate `Filter.by_property(...).equal(rel)`
# or `.like(...)` matches on TOKENS, not the exact string, and can OVER-DELETE
# sibling files whose token set overlaps (live-diagnosed 2026-07-04: a
# `Like "*.claude/state/*"` would have swept ~5.5k REAL functions whose backup
# copies share the `claude`/`state` tokens). The ONLY safe delete is: read the
# raw property back per row, compare in PYTHON (exact string / on-disk test),
# and `delete_by_id` ONLY the confirmed matches. This mirrors
# `migrations/codegraph_collection/6_to_7.py::_purge_transient_rows` and is the
# single home for the deleted-file prune (FIX-B), the orphan-clear (D1) and the
# per-file entity reconcile (WP-C). NEVER add a tokenized Like/Equal DELETE
# elsewhere.
# ---------------------------------------------------------------------------

#: Narrowed-read paging for ``delete_file_rows_exact(narrow_filter=...)``.
#: A FILTERED read cannot use the UUID cursor (Weaviate rejects ``after``
#: combined with ``where``), so it pages by offset - and Weaviate refuses any
#: page whose ``offset + limit`` exceeds QUERY_MAXIMUM_RESULTS (default
#: 10,000; the live "query maximum results exceeded" failure on a 70k-row
#: source purge, which asked for offset 10,000). The narrowed read therefore
#: stays INSIDE that window and hands a larger match set to the whole-class
#: cursor (:func:`vco_lib.codegraph_cursor.iter_class`), which has no cap.
_NARROW_PAGE_SIZE = 1000
_NARROW_RESULT_WINDOW = 10_000
_NARROW_MAX_PAGES = _NARROW_RESULT_WINDOW // _NARROW_PAGE_SIZE

#: Above this many distinct walked paths the entity reconcile stops issuing
#: per-path narrowed reads and pays ONE full scan per collection instead (a
#: whole-repo walk is already O(repo); an incremental / single-file walk must
#: not pay a full collection scan per drain — measured 3.2 s for a 24k-row
#: CodeFunction class vs 30 ms for one narrowed read).
_RECONCILE_NARROW_MAX_PATHS = 32


def _fetch_narrowed_rows(coll, read_props, narrow_filter, return_references=None) -> "Optional[list]":
    """Read back ONLY the rows matching ``narrow_filter`` (candidate selection).

    Returns the COMPLETE candidate list, or ``None`` when the narrowed read
    could not be completed (error, or the page cap was hit) — the caller then
    falls back to the full scan, so completeness is never traded away.

    Safety note: narrowing may only ever change WHICH rows are read back, never
    HOW the delete is decided. A word-tokenized ``.equal(path)`` matches a
    SUPERSET of the exact-string rows (identical token set), so it can
    over-fetch (harmless — the Python exact-compare predicate rejects those)
    but can never miss an exact-path row.

    ``return_references`` (v0.2.107 CG-3: the analyzer's scoped cross-reference
    read) resolves links with their own bounded property lists.
    """
    rows: list = []
    extra = {} if return_references is None else {"return_references": return_references}
    try:
        for page in range(_NARROW_MAX_PAGES):
            res = coll.query.fetch_objects(
                filters=narrow_filter,
                limit=_NARROW_PAGE_SIZE,
                offset=page * _NARROW_PAGE_SIZE,
                return_properties=list(read_props),
                **extra,
            )
            objs = list(getattr(res, "objects", None) or [])
            rows.extend(objs)
            if len(objs) < _NARROW_PAGE_SIZE:
                return rows
    except Exception as exc:  # noqa: BLE001 — fall back to the full scan
        logger.warning(
            "codegraph delete: narrowed read failed on %s (%s) — full scan",
            getattr(coll, "name", "?"), exc,
        )
        return None
    # Not a failure: the match set is larger than Weaviate's offset window,
    # so the whole-class cursor reads it (no row is ever missed).
    logger.info(
        "codegraph delete: narrowed read on %s matches more than %d rows — "
        "cursor scan of the whole class",
        getattr(coll, "name", "?"), _NARROW_RESULT_WINDOW,
    )
    return None


def fetch_narrowed_rows(coll, read_props, narrow_filter, return_references=None) -> "Optional[list]":
    """Public name of :func:`_fetch_narrowed_rows` (the ONE narrowed read)."""
    return _fetch_narrowed_rows(coll, read_props, narrow_filter, return_references)


def narrowed_or_all_rows(coll, read_props, narrow_filter, call_site: str):
    """The candidate rows of one decision: the narrowed read when
    ``narrow_filter`` is given and completes, else the whole class through the
    ONE cursor (:func:`vco_lib.codegraph_cursor.iter_class`).

    Narrowing only changes WHICH rows are read back (see
    :func:`_fetch_narrowed_rows`); the caller still decides per row in Python.
    The whole-class arm raises ``CursorUndeterminable`` when the class could
    not be read - the caller must then decide nothing.
    """
    rows = None
    if narrow_filter is not None:
        rows = _fetch_narrowed_rows(coll, read_props, narrow_filter)
    if rows is not None:
        return rows
    return _iter_class(coll, call_site, return_properties=read_props)


def delete_file_rows_exact(
    coll,
    path_prop: str,
    match_fn,
    *,
    project: str = "",
    project_source: str = "",
    extra_props: "Optional[list]" = None,
    log_prefix: str = "",
    match_uuid_fn=None,
    narrow_filter=None,
    on_delete=None,
    note_left_out: bool = False,
) -> "tuple":
    """SAFE per-row delete: read the raw ``path_prop`` (plus ``project`` /
    ``project_source`` when scoping, plus any ``extra_props``) back for EVERY
    candidate row, test the raw values in PYTHON, and ``delete_by_id`` ONLY
    confirmed matches. Returns ``(deleted, failures)``.

    This is the ONE home for the tokenization-safe delete (see the module banner
    above). It NEVER hands ``path_prop`` to a Weaviate Like/Equal filter as the
    DELETE decision — those match on word tokens and can over-delete siblings.

    Args:
        coll: the Weaviate collection handle.
        path_prop: ``"path"`` (CodeModule) or ``"file_path"`` (Function/Class).
        match_fn: ``(raw_path: str, props: dict) -> bool`` — return True when
            the row is confirmed for deletion. Called with the raw property
            value already read back (never a tokenized filter result). ``props``
            carries ``path_prop`` + whatever scope / ``extra_props`` the class
            actually has. May be ``None`` when ``match_uuid_fn`` is supplied.
        project / project_source: when non-empty, a row is deleted ONLY if its
            stored ``project`` / ``project_source`` matches EXACTLY (Python
            ``==``) — scoping compared in Python for the same tokenization
            reason. Empty means "do not scope on that field".
        extra_props: additional property names the predicate needs (e.g.
            ``embed_revision`` for the orphan-clear's stale check). Only those
            the class actually has are requested; the predicate must tolerate a
            missing key.
        log_prefix: short label for the per-row failure log line.
        match_uuid_fn: v0.2.91 (WP-C) — ``(raw_path, props, uuid) -> bool``.
            When given it REPLACES ``match_fn`` and additionally receives the
            row's UUID, which the per-file entity reconcile needs ("was this
            exact row upserted by this walk?"). Same contract otherwise: the
            decision is made on values this helper itself read back.
        narrow_filter: v0.2.91 (WP-C) — optional Weaviate filter used to narrow
            WHICH rows are read back (candidate selection only; see
            :func:`_fetch_narrowed_rows`). ``None`` → full scan. Any narrowed
            read that cannot be completed falls back to the full scan.
        on_delete: v0.2.91 (WP-C) — optional ``(uuid: str, props: dict) -> None``
            audit callback fired after each SUCCESSFUL delete, so a destructive
            branch can log exactly which identities it removed. Best-effort: an
            audit failure never affects the delete accounting.
        note_left_out: v0.2.113 — the caller deletes rows of files left out of
            the graph: remember the folders for the project's one-time notice
            (:mod:`vco_lib.codegraph_left_out`).

    Soft-fail per row: a single ``delete_by_id`` error logs + continues so a
    transient failure can't wedge the caller, but the failure COUNT is
    propagated so the caller can flip success→partial and defer the version
    advance / re-attempt next run.
    """
    # Defense-in-depth: a class missing the path property would 500 the
    # iterator. Confirm the prop exists first; skip cleanly if not.
    read_props = [path_prop]
    if project:
        read_props.append("project")
    if project_source:
        read_props.append("project_source")
    for ep in (extra_props or []):
        if ep not in read_props:
            read_props.append(ep)
    try:
        cfg = coll.config.get()
        present = {p.name for p in cfg.properties}
        if path_prop not in present:
            return 0, 0
        # Only request props the class actually has (avoid a 500 on a variant
        # class); still compare in Python on whatever came back.
        read_props = [p for p in read_props if p in present] or [path_prop]
    except Exception:  # noqa: BLE001 — config probe is best-effort; fall through
        pass

    to_delete = []
    for obj in narrowed_or_all_rows(
        coll, read_props, narrow_filter,
        f"codegraph_resync.delete_file_rows_exact[{log_prefix or 'delete'}]",
    ):
        props = (getattr(obj, "properties", None) or {})
        raw = props.get(path_prop) or ""
        if project and (props.get("project") or "") != project:
            continue
        if project_source and (props.get("project_source") or "") != project_source:
            continue
        try:
            if match_uuid_fn is not None:
                hit = match_uuid_fn(raw, props, str(obj.uuid))
            else:
                hit = match_fn(raw, props)
        except Exception:  # noqa: BLE001 — a predicate error must never delete
            continue
        if hit:
            to_delete.append((obj.uuid, props))

    deleted = 0
    failures = 0
    gone = []
    for uid, props in to_delete:
        try:
            coll.data.delete_by_id(uuid=str(uid))
            deleted += 1
            gone.append((str(props.get("project_source") or ""), str(props.get(path_prop) or "")))
            if on_delete is not None:
                try:
                    on_delete(str(uid), props)
                except Exception:  # noqa: BLE001 — audit never affects the delete
                    pass
        except Exception as exc:  # noqa: BLE001 — never wedge on one row
            if _delete_is_already_gone(exc):
                # Idempotent delete: the row is gone, which is the whole point
                # of the call. Not counted as a failure (NIT-3) — see
                # `_delete_is_already_gone` for why counting it manufactured a
                # self-perpetuating "partial" run.
                logger.debug(
                    "%s: %s in %s was already gone (idempotent delete): %s",
                    log_prefix or "delete", uid, getattr(coll, "name", "?"), exc,
                )
                continue
            failures += 1
            print(
                f"⚠️  {log_prefix or 'delete'}: delete_by_id failed for {uid} in "
                f"{getattr(coll, 'name', '?')}: {exc}",
                file=sys.stderr,
            )
    if note_left_out and gone:
        from vco_lib.codegraph_left_out import note

        note(str(getattr(coll, "name", "")), gone)
    return deleted, failures


#: Phrases that on their OWN identify an already-gone OBJECT.
_ALREADY_GONE_PHRASES = (
    "no object with id",
    "could not find object",
    "object was not found",
    "object not found",
)

#: A generic "missing" phrase counts only together with an object/uuid SUBJECT.
#: Weaviate's live 500 signature ``subtract prop lengths: property not found``
#: contains "not found" but is a REAL failure about a schema property, not a
#: missing row — ``tests/test_codegraph_prune_failure_status.py`` pins that it
#: keeps reaching the prune-failure chain, and it caught exactly this
#: over-broad match during the v0.2.91 fix round.
_MISSING_PHRASES = ("not found", "does not exist", "no such")
_OBJECT_SUBJECTS = ("object", "uuid")


def _delete_is_already_gone(exc: BaseException) -> bool:
    """Is ``exc`` a ``delete_by_id`` failure meaning the row is already gone?

    v0.2.91 fix-round (NIT-3). ``delete_by_id`` is IDEMPOTENT in intent: the
    post-condition the caller wants is "this UUID no longer exists". A narrowed
    read pages with ``offset`` (see :func:`_fetch_narrowed_rows`), so under
    concurrent mutation — another code-graph writer (the HEAD catch-up, a
    launcher build) running while a resync walk reconciles — the same row can
    legitimately be listed twice, or vanish
    between the read and the delete. Counting that as a FAILURE propagates
    ``success -> partial`` through ``_prune_failures``, which defers the
    revision advance and re-spawns the whole background resync next update: a
    self-perpetuating "partial" state produced by an operation that in fact
    achieved exactly what it set out to achieve.

    Deliberately narrow: an explicit 404, an unambiguous already-gone phrase, or
    a "missing" phrase whose SUBJECT is an object/uuid. A permission error, a
    timeout, or a 500 about anything else — every case that leaves the row's
    fate UNKNOWN — still counts as a failure, because then the post-condition
    really is unproven.

    A carried ``status_code`` is AUTHORITATIVE (v0.2.91 re-review MINOR-A):
    the live v4 client raises delete errors with the boilerplate prefix
    "Object could not be deleted." + the response body, so EVERY live REST
    delete error contains the word "object" — prose matching over that shape
    would absolve a 5xx whose body merely mentions "not found" (live-observed:
    ``subtract prop lengths: property not found``). When the exception says
    500, it is 500; prose heuristics apply only to statusless exceptions
    (fakes, other transports).
    """
    sc = getattr(exc, "status_code", None)
    if sc is not None:
        return sc == 404
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(phrase in text for phrase in _ALREADY_GONE_PHRASES):
        return True
    return any(p in text for p in _MISSING_PHRASES) and any(
        s in text for s in _OBJECT_SUBJECTS
    )


def _narrow_filter_for_paths(path_prop: str, paths) -> "Optional[object]":
    """Build the candidate-narrowing filter for ``paths`` (or None when the
    weaviate Filter class is unavailable / the build fails → full scan)."""
    try:
        from weaviate.classes.query import Filter
    except Exception:  # noqa: BLE001 — no Filter (fakes / partial install)
        return None
    try:
        legs = [Filter.by_property(path_prop).equal(p) for p in paths if p]
        if not legs:
            return None
        return legs[0] if len(legs) == 1 else Filter.any_of(legs)
    except Exception as exc:  # noqa: BLE001 — never gate the reconcile on this
        logger.debug("codegraph reconcile: narrow filter unavailable: %s", exc)
        return None


def open_walked_file_scope(walked: "dict", key: "tuple") -> "Optional[dict]":
    """Open a per-file reconcile scope for ``key`` and WITHDRAW any earlier
    authorisation it already carried. Returns what was withdrawn (or ``None``).

    v0.2.91 fix-round (MINOR-5). ``walked`` maps ``(project_source, rel_path)``
    to the UUIDs a walk upserted for that file, and
    :func:`reconcile_walked_file_rows` DELETES every row anchored to a listed
    file whose UUID is not in that set. The commit that populates it happens per
    ``write_file_extraction`` CALL, but a single file can be written by TWO
    passes (a ``.svelte`` file goes through the svelte pass and the javascript
    pass; ``--extra-path`` roots re-walk shared paths).

    Without the withdrawal, pass A's commit left the file authorised while pass
    B died mid-write — so pass B's perfectly valid rows were absent from the
    keep-set and the reconcile deleted them. It self-heals on the next full
    walk, but it breaches the invariant the whole design rests on: **a partial
    walk never authorises a delete.** Withdraw on open, restore on commit, and
    the authorisation is only ever as good as the LAST completed pass.
    """
    return (walked or {}).pop(key, None)


#: Scope key naming the collections whose rows of a file this walk must NOT
#: judge (v0.2.105 fix round, M1). A best-effort producer whose failure looks
#: exactly like "nothing to write" — the config links of a code file
#: (``codegraph_config_refs.link_groups``: the config index could not be built,
#: or linking raised) — withholds judgement instead: zero links written on
#: FAILURE is not evidence that the file's old link rows are gone, so the
#: reconcile leaves that file's rows in that collection alone. A later walk
#: whose producer works judges them again. Never a collection name (``__``).
UNJUDGED_SCOPE_KEY = "__unjudged__"


def withhold_file_judgment(analyzer: Any, collection_name: str) -> bool:
    """Mark ``collection_name`` unjudged in the analyzer's OPEN per-file scope.

    Returns True when a scope was open (and is now marked). The mark rides the
    scope's ``written`` map, so :func:`commit_walked_file_scope` carries it
    with the file's UUIDs, and a second pass over the same file keeps it (the
    union rule: withheld by either pass ⇒ not judged — conservative)."""
    pending = getattr(analyzer, "_reconcile_pending", None)
    if pending is None or not collection_name:
        return False
    pending[1].setdefault(UNJUDGED_SCOPE_KEY, set()).add(str(collection_name))
    return True


def commit_walked_file_scope(
    walked: "dict", key: "tuple", written: "Optional[dict]", prev: "Optional[dict]",
) -> None:
    """Commit a scope opened by :func:`open_walked_file_scope`.

    Restores the withdrawn ``prev`` together with this pass's ``written`` UUIDs,
    so two SUCCESSFUL passes over one file keep the UNION of their rows (pass B
    must never authorise deleting pass A's entities). Reached only when every
    write for the file succeeded.
    """
    slot = walked.setdefault(key, {})
    for coll_name, uuids in (prev or {}).items():
        slot.setdefault(coll_name, set()).update(uuids)
    for coll_name, uuids in (written or {}).items():
        slot.setdefault(coll_name, set()).update(uuids)


def reconcile_walked_file_rows(
    collections,
    walked: "dict",
    *,
    project_name: str,
    primary_sources: "Optional[set]",
    deleter,
    walked_sources: "Optional[set]" = None,
    audit_root: "Optional[Path]" = None,
    narrow_max_paths: int = _RECONCILE_NARROW_MAX_PATHS,
    log_prefix: str = "entity-reconcile",
    strict_source: bool = False,
) -> "tuple":
    """v0.2.91 (WP-C): per-file entity reconciliation — delete rows anchored to
    a file this walk ACTUALLY walked whose UUIDs this walk did NOT upsert.

    Why this exists (the entity-orphan immortality class)
    -----------------------------------------------------
    Row UUIDs are deterministic on ``project::project_source::file_path::full_name``
    (``analyze_code_graph._deterministic_uuid``). Ordinary refactoring — moving
    ``install.select_summary_backend`` into ``vco_lib/embedding_selection.py``,
    renaming a class, deleting a helper — makes an entity vanish while its FILE
    survives. The re-walk of that file upserts only the entities that still
    exist, so the vanished entity's UUID is never written again and its row
    keeps its NULL/stale ``embed_revision`` forever:

    * the D1 orphan-clear deletes only rows whose stored FILE is gone from disk
      — this file exists, so nothing deletes them;
    * ``--prune-stale`` is deliberately never forwarded by the resync driver
      (C-1: pruning from a hash-skipping selective walk would destroy the
      converged graph), so that deletion path is closed too;
    * ``codegraph_row_classify.classify_row`` scores them ``owed`` (stale +
      reachable + non-ignored + primary-source) — it cannot know the ENTITY is
      gone.

    Consequence: the R-6 owed-probe can never reach zero, the
    ``codegraph_embed_resync_pending`` ledger entry can never clear (both clear
    paths gate on a positive zero), and every ``--update`` re-spawns a full
    background resync walk. Live-measured floor on the 2026-08-23 investigation
    machine: 12 rows, unchanged across a month of updates.

    Scope + safety (the same invariants as the sibling deletes)
    -----------------------------------------------------------
    * **Only walked files.** ``walked`` is keyed ``(project_source, rel_path)``
      and populated ONLY after a file's writes ALL succeeded (a mid-file failure
      never commits its scope), so a partial walk can never authorise a delete.
      Rows of files this walk did not visit are untouched BY CONSTRUCTION — this
      is what makes the pass safe under selective / single-file walks.
    * **Tenant isolation (B1).** A PRIMARY walk (current source empty or in
      ``primary_sources``) judges only rows whose stored ``project_source`` is
      empty or in ``primary_sources``; an ``--extra-path`` walk judges only rows
      whose stored source equals that root EXACTLY. Rows of another source root
      converge on their own root's walk and are never touched here.
    * **Project scoping.** ``project`` is compared in Python by the deleter;
      identity-drifted rows (a different ``project`` value) belong to the
      identity sweep, not here.
    * **Stamped-but-not-read roots are skipped** (``walked_sources``). A
      walked file keyed under a root the walk did NOT read is never judged:
      its entity set is not authoritative for that root (the walked tree may
      legitimately lack an entity the other root still has). Its shape once
      came from the per-edit worktree canonicalisation (``--canonical-source``,
      retired in v0.2.107); the guard stays so no caller can reintroduce the
      delete.
    * **One deleter.** Every delete goes through ``deleter``
      (``delete_file_rows_exact``) — exact-Python-compare + ``delete_by_id``.
    * **Audited.** Every deleted identity is printed (UUID + full_name + path)
      and, when ``audit_root`` is given, one ``record_auto_resolution`` row is
      appended to ``<root>/.claude/logs/auto-resolutions.jsonl``.

    Old-identity duplicate rows (two rows for the same entity, one seeded under
    a legacy ``project_source``) are deleted by the same pass — approved
    decision #11: they serve stale search results today, so removing them
    improves retrieval.

    Args:
        collections: iterable of ``(collection, path_prop)`` — the file-anchored
            collections (MUST match ``_RESYNC_PROBE_BASES`` / the analyzer's
            ``_build_stale_file_set`` scope, else the owed gate and this pass
            would disagree again).
        walked: ``{(project_source, rel_path): {collection_name: {uuid, ...}}}``.
        project_name: the ``project`` value this walk stamps.
        primary_sources: POSIX forms of the primary repo root. ``None`` →
            tenancy cannot be judged → NOTHING is deleted (fail-open).
        deleter: the ``delete_file_rows_exact`` callable (injected so the
            analyzer's module-global alias — and any test monkeypatch of it —
            governs).
        walked_sources: POSIX forms of the source roots this walk actually READ
            FILES FROM (primary root + any ``--extra-path`` roots). A group
            whose stamped source is not among them is skipped (see the
            worktree rule above). ``None`` disables the check.
        audit_root: repo root for the auto-resolutions audit row (optional).
        narrow_max_paths: walked-path count at/below which per-path narrowed
            reads are used instead of a full collection scan.
        strict_source: v0.2.100 (``--as-extra-path``): a row with an EMPTY
            ``project_source`` is never judged (see
            ``codegraph_row_classify.source_is_owned``).

    Returns ``(deleted, failures)``; every per-collection failure soft-fails.
    """
    if not walked or not project_name:
        return (0, 0)
    if primary_sources is None:
        # No positively-resolved primary root → tenancy is unknowable → never
        # delete on uncertainty (same fail-open rule as the D1 orphan-clear).
        return (0, 0)

    by_source: dict = {}
    for key, per_coll in (walked or {}).items():
        try:
            src, rel = key
        except Exception:  # noqa: BLE001 — malformed key → skip, never delete
            continue
        if not rel:
            continue
        by_source.setdefault(str(src or ""), {})[str(rel)] = (per_coll or {})

    total_deleted = 0
    total_failures = 0
    audit_lines: list = []
    for src, paths in by_source.items():
        if walked_sources is not None and src and src not in walked_sources:
            # Stamped a root this walk did not read files from: not
            # authoritative — never delete.
            logger.info(
                "%s: skipping %d walked path(s) stamped %r — this walk read a "
                "different tree",
                log_prefix, len(paths), src,
            )
            continue
        is_primary = (not src) or (src in primary_sources)
        for coll, path_prop in collections:
            if coll is None:
                continue
            coll_name = getattr(coll, "name", "") or ""

            def _match(
                raw_path, props, uid,
                _paths=paths, _cn=coll_name, _src=src, _prim=is_primary,
            ) -> bool:
                keep_map = _paths.get(raw_path)
                if keep_map is None:
                    return False  # file not walked by THIS pass → never touch
                if _cn in (keep_map.get(UNJUDGED_SCOPE_KEY) or ()):
                    return False  # a producer failed for this file → no evidence
                row_src = str(props.get("project_source") or "").strip()
                if _prim:
                    if not source_is_owned(row_src, primary_sources,
                                           strict=strict_source):
                        return False  # extra-path tenant (B1) / unprovable (strict)
                elif row_src != _src:
                    return False  # another tenant's row
                return str(uid) not in (keep_map.get(_cn) or ())

            def _audit(uid, props, _cn=coll_name, _pp=path_prop) -> None:
                ident = (
                    props.get("full_name")
                    or props.get(_pp)
                    or ""
                )
                line = f"{_cn} {uid} {ident} [{props.get(_pp) or ''}]"
                audit_lines.append(line)
                print(f"   🧹 {log_prefix}: deleted {line}")

            narrow = None
            if len(paths) <= narrow_max_paths:
                narrow = _narrow_filter_for_paths(path_prop, paths)
            try:
                deleted, failures = deleter(
                    coll,
                    path_prop,
                    None,
                    project=project_name,
                    match_uuid_fn=_match,
                    extra_props=["project_source", "full_name"],
                    narrow_filter=narrow,
                    on_delete=_audit,
                    log_prefix=log_prefix,
                )
            except Exception as exc:  # noqa: BLE001 — per-collection soft-fail
                logger.warning(
                    "%s: %s failed: %s", log_prefix, coll_name or "?", exc
                )
                continue
            total_deleted += deleted
            total_failures += failures

    if total_deleted and audit_root is not None:
        try:
            from vco_lib.deferral_emit import record_auto_resolution

            record_auto_resolution(
                Path(audit_root),
                "codegraph_entity_rows_reconciled",
                action="deleted code-graph rows for entities removed from walked files",
                detail=(
                    f"project={project_name} deleted={total_deleted} "
                    f"failures={total_failures}: " + "; ".join(audit_lines[:40])
                    + (f" (+{len(audit_lines) - 40} more)"
                       if len(audit_lines) > 40 else "")
                ),
                log=logger,
            )
        except Exception as exc:  # noqa: BLE001 — audit trail is best-effort
            logger.warning("%s: could not record auto-resolution: %s",
                           log_prefix, exc)
    return (total_deleted, total_failures)


def _count_stale_in_collection(
    coll,
    current_revision: int,
    *,
    path_prop: str = "file_path",
    reachable_fn=None,
    primary_sources: "Optional[set]" = None,
    index_dot_claude: bool = True,
    owed_paths: "Optional[set]" = None,
) -> Optional[int]:
    """Count rows a re-walk is genuinely OWED in one collection.

    ``owed_paths`` (v0.2.107, the revision heal): when given, the stored path
    of every row counted owed is added to it (classified tier only — it needs
    ``reachable_fn``), so the driver lists the owed files in the same cursor
    pass that counts them.

    v0.2.75 (P1b-1): the per-row decision routes through the ONE shared
    classifier (``vco_lib.codegraph_row_classify.classify_row`` — the same
    function the analyzer's orphan-clear mirrors), so the probe and the
    purge can never disagree again about which rows count. A row is counted
    iff it classifies ``"owed"``: stale AND reachable AND non-ignored AND
    primary-source. Everything the classifier calls ``"purgeable"`` —
    deleted-file orphans (R3, v0.2.74), transient ``.claude/state/`` scratch
    (F2/F4), pathless rows, ignore-set rows — is NOT owed: the analyzer's
    orphan-clear deletes those on its next walk, and counting them here kept
    the owed state permanently non-zero → every ``--update`` re-triggered a
    whole-repo resync (the "not converged" loop; pathless + ignored-path
    were the two IMMORTAL classes pre-v0.2.75). Extra-path rows
    (``project_source`` outside ``primary_sources``) classify ``"not_owed"``
    and converge on their own root's walk.

    Bounded cost: a one-row, property-free filtered read answers the converged
    case without an Aggregate. A positive or failed probe falls through to the
    classified scan, which returns the exact count.

    Tiers:
      1. ``fetch_objects(limit=1, return_properties=[])`` with the NULL-safe
         stale filter — a property-free existence probe.
      2. Full scan classified client-side — covers old null-index schemas and
         returns the exact owed count.

    Returns ``None`` when neither tier could run (undeterminable — the caller
    must NOT treat that as zero).
    """
    try:
        from weaviate.classes.query import Filter

        flt = (
            Filter.by_property("embed_revision").not_equal(int(current_revision))
            | Filter.by_property("embed_revision").is_none(True)
        )
        probe = coll.query.fetch_objects(
            filters=flt, limit=1, return_properties=[],
        )
        if not getattr(probe, "objects", None):
            return 0
    except Exception:  # noqa: BLE001 — fall to the NULL-safe scan
        pass

    # Full NULL-safe scan. Reads embed_revision (+ the path property when R3
    # reachability filtering is on, + project_source when source-scoping is on
    # AND the class actually has it — requesting an absent property 500s the
    # iterator on schema variants, mirroring the 6_to_7 config-probe defense).
    read_props = ["embed_revision"]
    if reachable_fn is not None and path_prop not in read_props:
        read_props.append(path_prop)
    want_source = primary_sources is not None
    if want_source:
        try:
            cfg = coll.config.get()
            present = {p.name for p in cfg.properties}
            if "project_source" in present:
                read_props.append("project_source")
            else:
                want_source = False  # class predates the property → no scoping
        except Exception:  # noqa: BLE001 — probe best-effort; skip the scoping
            want_source = False
    try:
        stale = 0
        for obj in _iter_class(
            coll, "codegraph_resync._count_stale_in_collection", return_properties=read_props,
        ):
            props = getattr(obj, "properties", None) or {}
            if reachable_fn is None:
                # Pre-R3 tier: no root/predicate → revision-only counting
                # (classify_row would fail open toward "owed" for every
                # path-bearing row anyway). v0.2.82 (WP-2 task 3): the inline
                # NULL/int-mismatch check is now the ONE guards helper, so the
                # resync count and the analyzer's re-walk agree by construction.
                if _guards_is_row_revision_stale(
                    props.get("embed_revision"), int(current_revision)
                ):
                    stale += 1
                continue
            # v0.2.75 (P1b-1): ONE shared decision — count iff "owed".
            verdict = classify_row(
                props,
                None,  # reachability comes via the memoized reachable_fn
                path_prop=path_prop,
                current_revision=int(current_revision),
                index_dot_claude=index_dot_claude,
                primary_sources=primary_sources if want_source else None,
                reachable_fn=reachable_fn,
            )
            if verdict == "owed":
                stale += 1
                if owed_paths is not None and props.get(path_prop):
                    owed_paths.add(str(props.get(path_prop)))
        return stale
    except Exception as exc:  # noqa: BLE001 — undeterminable
        logger.warning(
            "codegraph resync: stale count failed on %s: %s",
            getattr(coll, "name", "?"), exc,
        )
        # If the aggregate DID give a positive count but the R3 scan failed, we
        # cannot safely subtract orphans — return None (undeterminable) rather
        # than a possibly-wrong number. The caller treats None conservatively
        # (never a wrong "converged").
        return None


def count_stale_rows(
    project_name: str,
    *,
    current_revision: Optional[int] = None,
    analyzer_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
    index_dot_claude: bool = True,
    owed_paths: "Optional[set]" = None,
) -> Optional[dict]:
    """R-6 (v0.2.73): per-collection count of rows owed a re-embed.

    ``owed_paths`` (v0.2.107): a set the stored path of every owed row is
    added to (needs ``repo_root``) — the revision heal's file listing, taken
    in the same pass (:mod:`vco_lib.codegraph_revision_heal`).

    Probes ``<Prefix>_{CodeModule,CodeClass,CodeFunction}`` (the collections
    a re-walk can actually converge — MUST MATCH the analyzer's
    ``_build_stale_file_set`` scope) for rows whose ``embed_revision`` is
    NULL or differs from the current revision.

    R3 (v0.2.74): when ``repo_root`` is provided, count only REACHABLE stale
    rows — a stale row whose stored path was deleted from disk (an orphan) is
    excluded, because nothing re-walks a deleted file so it can never converge.
    Counting orphans kept the owed state non-zero forever → every ``--update``
    re-triggered a whole-repo resync (the "not converged" loop). The analyzer's
    D1 orphan-clear deletes those rows; this filter stops counting them so the
    owed-probe reaches 0. Bounded: per-collection the cheap aggregate gates the
    scan (aggregate 0 → return 0 with NO per-row scan). ``repo_root`` absent →
    pre-R3 behaviour (count all stale, orphans included — conservative: never a
    wrong "converged", just an occasional un-clearable owed loop on a shrunk
    repo, which is the pre-fix status quo).

    Returns ``{collection_name: stale_count}`` (absent collections count 0),
    or ``None`` when the answer is undeterminable (Weaviate down, prefix
    unresolvable, a collection unprobeable). Callers gate SKIPPING on a
    positive all-zero result only — ``None`` means "cannot positively
    confirm", never "converged".
    """
    if not project_name:
        return None
    if current_revision is None:
        current_revision = _resolve_embed_revision(analyzer_path)
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return None

    # R3: build the memoized on-disk reachability predicate ONCE for the whole
    # probe run (shared across the 3 collections; one syscall per unique path).
    # None when repo_root is not supplied → R3 disabled, count all stale.
    reachable_fn = _make_reachability_filter(repo_root)

    # v0.2.74 (Fable-review F2): the primary root's POSIX forms (raw +
    # resolved) — rows stamped with a DIFFERENT non-empty project_source are
    # extra-path rows a primary walk can never re-stamp → excluded from the
    # owed count (mirrors the analyzer orphan-clear's B1 scoping). None when
    # repo_root is absent (scoping off, pre-fix behaviour).
    primary_sources = primary_sources_for(repo_root)

    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return None
        counts: dict = {}
        for base in _RESYNC_PROBE_BASES:
            coll_name = f"{prefix}_{base}"
            coll, status = _open_collection(client, coll_name, "resync")
            if status == _COLL_ABSENT:
                # A class that does not exist holds no stale rows — a
                # POSITIVE zero, unlike the error arm below.
                counts[coll_name] = 0
                continue
            if status == _COLL_ERROR:
                return None
            n = _count_stale_in_collection(
                coll,
                current_revision,
                path_prop=_PROBE_PATH_PROP.get(base, "file_path"),
                reachable_fn=reachable_fn,
                primary_sources=primary_sources,
                # v0.2.75 (P1b-1): the classifier's ignore-set gate needs the
                # per-project `.claude` decision so a user project's stale
                # `.claude/**` rows (walk-excluded there) are not counted
                # owed forever, while the orchestrator root (which indexes
                # `.claude/` as first-party source) keeps counting them.
                index_dot_claude=index_dot_claude,
                owed_paths=owed_paths,
            )
            if n is None:
                return None
            counts[coll_name] = n
        return counts


# ── v0.2.96 (M-2): truncation-exposure probes ────────────────────────────────
#
# The exposure-conditional one-time re-embed (register issue 8 / review M-2;
# state machine and per-project marker in `vco_lib.code_embed_exposure` —
# the machine-level `observed` evidence block plus a `healed` map that
# discharges the owed state ONE PROJECT AT A TIME).
# Two row-side operations live HERE because this module owns the Weaviate
# client build, the collection-prefix resolution and the revision constant —
# the exposure module stays storage-agnostic.
#
# MUST MATCH templates/scripts/analyze_code_graph.py::_EMBED_REVISION_VECTORLESS
# (0 is never a valid CODEGRAPH_EMBED_REVISION — history starts at 1 — so a
# demoted row stays visibly stale: the fingerprint gate re-writes it on the
# next visit, which is exactly the forced re-embed the heal wants).
_EXPOSURE_DEMOTE_REVISION = 0


def has_rows_at_current_revision(
    project_name: str,
    *,
    current_revision: Optional[int] = None,
    analyzer_path: Optional[Path] = None,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> Optional[bool]:
    """M-2 COMPLETION EVIDENCE: does ANY stored row sit at the current
    embed revision?  Tri-state: ``True`` / ``False`` (positively none) /
    ``None`` (undeterminable — the caller must NOT read that as "no").

    Why this is the strongest available historical signal (chosen over
    launcher.db ``code_graph_builds`` rows and resync logs):

    * it is the DATA ITSELF — a row at the current revision can only exist
      because an analyze walk COMPLETED and stamped it, on this machine,
      through this machine's embed service.  A build-tracker row only proves
      a record was written (and pre-v0.2.91 terminal reports false-FAILED
      successful walks, so the status column lies for exactly the older
      era a truncating image was serving); a log file proves only that a
      process printed a line, and logs rotate.
    * it exists on EVERY install (CLI-only machines have no launcher GUI;
      hub registration is best-effort) and needs no version history.
    * it identifies exactly the population at risk: rows BELOW the current
      revision already re-embed on any walk (fail-safe), and NULL-revision
      pre-migration rows likewise — only rows AT the current revision with
      correct content hashes are the ones every gate skips forever.

    Probes the same three file-anchored bases as :func:`count_stale_rows`
    (``_RESYNC_PROBE_BASES``) with a one-row, property-free read; short-
    circuits on the first positive.  Never raises.
    """
    if not project_name:
        return None
    if current_revision is None:
        current_revision = _resolve_embed_revision(analyzer_path)
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return None

    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return None
        try:
            from weaviate.classes.query import Filter

            flt = Filter.by_property("embed_revision").equal(int(current_revision))
            for base in _RESYNC_PROBE_BASES:
                coll_name = f"{prefix}_{base}"
                coll, status = _open_collection(
                    client, coll_name, "current-revision probe",
                )
                if status == _COLL_ABSENT:
                    continue
                if status == _COLL_ERROR:
                    return None
                try:
                    probe = coll.query.fetch_objects(
                        filters=flt, limit=1, return_properties=[],
                    )
                    if getattr(probe, "objects", None):
                        return True
                except Exception as exc:  # noqa: BLE001 — undeterminable, never False
                    logger.warning(
                        "codegraph resync: current-revision probe failed on %s: %s",
                        coll_name, exc,
                    )
                    return None
            return False
        except Exception as exc:  # noqa: BLE001 — never raises (docstring contract)
            logger.warning(
                "codegraph resync: current-revision probe unavailable: %s", exc
            )
            return None


def demote_current_revision_rows(
    project_name: str,
    *,
    current_revision: Optional[int] = None,
    analyzer_path: Optional[Path] = None,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
    vector_slot: Optional[str] = None,
) -> Optional[dict]:
    """M-2 HEAL: demote every row AT the current revision to the vectorless
    sentinel (``embed_revision=0``) so the EXISTING revision gate forces
    exactly those rows to re-embed on the walk that follows.

    This is the "one-time embed_revision bump" inverted: instead of raising
    the analyzer's constant (which would re-embed on EVERY machine and could
    never be stamped back without an extra pass), the stored side is dropped
    to the sentinel the v0.2.73 R-2 machinery already treats as "no valid
    vector — owed".  Properties-only ``data.update`` per row: vectors and
    content hashes are untouched, so retrieval keeps working throughout and
    the heal is RESUMABLE — a walk that dies mid-run leaves the demoted rows
    visibly owed, and a re-run of this function skips rows already at 0.

    Scope: the three file-anchored bases a walk can converge
    (``_RESYNC_PROBE_BASES``) — demoting CodeAPI/CodeInteraction rows would
    risk the C-3 interlock (rows a walk cannot re-stamp keep the owed state
    non-zero forever), and the over-window bodies the truncating image
    corrupted live in Module/Class/Function rows.

    Returns ``{"demoted": N, "failed": M}`` or ``None`` when undeterminable
    (client/prefix/collection failure).  Per-row update failures are counted
    in ``failed`` (the driver keeps the marker owed when ``failed > 0`` —
    clearing it over un-demoted rows would silently under-heal).  Never
    raises.

    v0.2.102 (W1-C S4) — ``vector_slot``: the vectorless-row audit's mode.
    The cursor also fetches that slot's vector (``include_vector=[slot]``) and
    demotes ONLY current-revision rows whose slot is positively empty
    (``codegraph_guards.slot_vector_present is False``). Every other row —
    vector present, or a payload that cannot be judged — is left alone. A
    class that does not declare the slot is skipped, because a re-embed cannot
    add a slot. Those rows are invisible to the revision-based census and to
    the per-file gate; once demoted, both see them, and the walk's
    vector-aware fingerprint re-embeds them.
    """
    if not project_name:
        return None
    if current_revision is None:
        current_revision = _resolve_embed_revision(analyzer_path)
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return None

    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return None
        totals = {"demoted": 0, "failed": 0}
        for base in _RESYNC_PROBE_BASES:
            coll_name = f"{prefix}_{base}"
            coll, status = _open_collection(client, coll_name, "exposure demote")
            if status == _COLL_ABSENT:
                continue
            if status == _COLL_ERROR:
                return None
            iter_kwargs: dict = {"return_properties": ["embed_revision"]}
            if vector_slot:
                if vector_slot not in (_collection_vector_slots(coll) or ()):
                    continue  # undeclared slot: nothing a re-embed could fill
                iter_kwargs["include_vector"] = [vector_slot]
            try:
                for obj in _iter_class(
                    coll, "codegraph_resync.demote_current_revision_rows", **iter_kwargs,
                ):
                    props = getattr(obj, "properties", None) or {}
                    # Already-stale rows (NULL / 0 / older) re-embed on any
                    # walk — demoting them would be a pointless write.
                    if _guards_is_row_revision_stale(
                        props.get("embed_revision"), int(current_revision)
                    ):
                        continue
                    if vector_slot and _slot_vector_present(
                        getattr(obj, "vector", None), vector_slot,
                    ) is not False:
                        continue  # vector present / unjudgeable → leave alone
                    try:
                        coll.data.update(
                            uuid=str(obj.uuid),
                            properties={
                                "embed_revision": _EXPOSURE_DEMOTE_REVISION
                            },
                        )
                        totals["demoted"] += 1
                    except Exception as exc:  # noqa: BLE001 — count, keep going
                        totals["failed"] += 1
                        logger.warning(
                            "codegraph resync: exposure demote failed on %s "
                            "row %s: %s", coll_name, getattr(obj, "uuid", "?"), exc,
                        )
            except Exception as exc:  # noqa: BLE001 — undeterminable collection
                logger.warning(
                    "codegraph resync: exposure demote failed on %s: %s",
                    coll_name, exc,
                )
                return None
        return totals


def list_owed_row_identities(
    project_name: str,
    *,
    repo_root: Optional[Path],
    current_revision: Optional[int] = None,
    analyzer_path: Optional[Path] = None,
    index_dot_claude: bool = True,
    limit: int = 12,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> "Optional[list]":
    """v0.2.91 (WP-C): enumerate the IDENTITIES of the rows the owed gate counts.

    The driver calls this only on a NO-PROGRESS run (a walk finished and the
    owed count is byte-identical to the pre-walk count), so the ledger entry can
    name WHICH rows are stuck instead of only how many. Without it, a stuck
    project's entry says "stale rows remain (CodeFunction: 9)" and neither the
    user nor their Claude can tell which nine — the exact diagnosis gap the
    2026-08-23 investigation had to close by hand-querying Weaviate.

    Uses the SAME classifier as the gate (``classify_row`` == ``"owed"``), so an
    identity listed here is by construction a row ``count_stale_rows`` counted.
    Returns a list of ``{"collection", "uuid", "full_name", "path"}`` dicts
    (capped at ``limit``), or ``None`` when undeterminable. Read-only.
    """
    if not project_name:
        return None
    if current_revision is None:
        current_revision = _resolve_embed_revision(analyzer_path)
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return None
    reachable_fn = _make_reachability_filter(repo_root)
    primary_sources = primary_sources_for(repo_root)

    out: list = []
    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return None
        for base in _RESYNC_PROBE_BASES:
            if len(out) >= limit:
                break
            coll_name = f"{prefix}_{base}"
            path_prop = _PROBE_PATH_PROP.get(base, "file_path")
            coll, status = _open_collection(client, coll_name, "owed-identities")
            if status != _COLL_OK:
                # Diagnosis is best-effort: a class that is absent or
                # unreadable simply contributes no NAMES to the report.
                continue
            read_props = ["embed_revision", path_prop, "project_source", "full_name"]
            try:
                for obj in _iter_class(
                    coll, "codegraph_resync.list_owed_row_identities",
                    return_properties=read_props,
                ):
                    if len(out) >= limit:
                        break
                    props = getattr(obj, "properties", None) or {}
                    if classify_row(
                        props,
                        repo_root,
                        path_prop=path_prop,
                        current_revision=int(current_revision),
                        index_dot_claude=index_dot_claude,
                        primary_sources=primary_sources,
                        reachable_fn=reachable_fn,
                    ) != "owed":
                        continue
                    out.append({
                        "collection": coll_name,
                        "uuid": str(getattr(obj, "uuid", "")),
                        "full_name": str(props.get("full_name") or ""),
                        "path": str(props.get(path_prop) or ""),
                    })
            except Exception as exc:  # noqa: BLE001 — per-collection soft-fail
                logger.warning(
                    "codegraph owed-identities: scan failed on %s: %s",
                    coll_name, exc,
                )
                continue
        return out


def classify_stale_kinds(
    project_name: str,
    *,
    current_revision: Optional[int] = None,
    floor_revision: int = 1,
    analyzer_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    index_dot_claude: bool = True,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> Optional[dict]:
    """v0.2.82 (WP-2 task 3): split the owed rows into ``embed_owed`` vs
    ``stamp_owed`` for the driver's convergence REPORT (reporting only).

    The owed-gate semantics are UNCHANGED: a ``stamp_owed`` row still counts as
    owed work (the pass that stamps it is cheap). This just lets the driver say
    WHY the remaining work is owed — a metadata-only revision bump produces
    ``stamp_owed`` rows (cheap ``data.update``, no re-embed), whereas a genuine
    embedding-space change produces ``embed_owed`` rows. Uses the SAME guards
    classifier (:func:`codegraph_guards.classify_stale_kind`) the analyzer's
    per-row decision uses, so the report can never disagree with the walk.

    v0.2.91 (WP-C): pass ``repo_root`` to make the report agree with the OWED
    GATE as well. Without it this counted RAW revision-stale rows — extra-path
    clones, deleted-file orphans, ignore-set and pathless rows — all of which
    :func:`count_stale_rows` correctly excludes, so the driver's log line read
    ``stale rows: 12, embed_owed=1896`` (internally inconsistent, and unusable
    for diagnosis). With ``repo_root`` the split is taken over exactly the rows
    ``codegraph_row_classify.classify_row`` calls ``"owed"``, so
    ``embed_owed + stamp_owed == sum(count_stale_rows(...).values())``.
    Omitting it preserves the pre-WP-C revision-only behaviour for callers that
    have no root.

    Returns ``{"embed_owed": N, "stamp_owed": M}`` (across the three
    file-anchored probe collections), or ``None`` when undeterminable (Weaviate
    down / prefix unresolvable). ``floor_revision`` defaults to 1 (the current
    ``_EMBED_SPACE_COMPATIBLE_FROM_REVISION``); callers that resolve a bumped
    floor pass it explicitly.
    """
    if not project_name:
        return None
    if current_revision is None:
        current_revision = _resolve_embed_revision(analyzer_path)
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return None

    # WP-C: the same owed-gate scoping the R-6 probe applies (None → the
    # pre-WP-C revision-only split).
    reachable_fn = _make_reachability_filter(repo_root)
    primary_sources = primary_sources_for(repo_root)

    split = {"embed_owed": 0, "stamp_owed": 0}
    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return None
        for base in _RESYNC_PROBE_BASES:
            coll_name = f"{prefix}_{base}"
            path_prop = _PROBE_PATH_PROP.get(base, "file_path")
            coll, status = _open_collection(client, coll_name, "stale-kind")
            if status == _COLL_ABSENT:
                continue
            if status == _COLL_ERROR:
                return None
            read_props = ["embed_revision"]
            if reachable_fn is not None:
                read_props.append(path_prop)
                read_props.append("project_source")
            try:
                for obj in _iter_class(
                    coll, "codegraph_resync.classify_stale_kinds",
                    return_properties=read_props,
                ):
                    props = getattr(obj, "properties", None) or {}
                    if reachable_fn is not None and classify_row(
                        props,
                        None,  # reachability comes via the memoized predicate
                        path_prop=path_prop,
                        current_revision=int(current_revision),
                        index_dot_claude=index_dot_claude,
                        primary_sources=primary_sources,
                        reachable_fn=reachable_fn,
                    ) != "owed":
                        continue  # not owed by the gate → not in the report
                    kind = _guards_classify_stale_kind(
                        props.get("embed_revision"),
                        current_revision=int(current_revision),
                        floor_revision=int(floor_revision),
                    )
                    if kind in split:
                        split[kind] += 1
            except Exception as exc:  # noqa: BLE001 — undeterminable
                logger.warning(
                    "codegraph stale-kind: scan failed on %s: %s", coll_name, exc
                )
                return None
        return split


def count_cleanup_owed_rows(
    project_name: str,
    *,
    repo_root: Path,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> Optional[int]:
    """A1 (v0.2.76 / CG-4): count PRIMARY-source rows whose file is gone from
    disk — REGARDLESS of revision.

    Why this exists (the CG-4 pure-deletion inertness gap): a ``git rm`` of a
    file whose rows are already at the CURRENT ``embed_revision`` leaves those
    rows embed-converged. ``count_stale_rows`` (which counts only ``"owed"``
    rows) correctly returns 0 for them — a re-walk cannot embed-converge a
    deleted file. So when such a deletion is the ONLY change, the resync gate
    sees a positive-zero stale count and returns ``not_owed``, and the
    analyzer (whose CG-4 whole-repo sweep, ``_clear_deleted_primary_rows``,
    WOULD purge those rows) is never spawned. The deleted file's rows keep
    surfacing in ``search_code_graph`` until the next real analyze — the same
    immortal-ish shape v0.2.75 P1b killed elsewhere.

    This probe closes the gap on the GATE side (classifier semantics stay
    intact — ``classify_row`` still calls a converged deleted row
    ``"not_owed"``): it counts exactly the rows the sweep would delete via the
    ONE shared predicate :func:`is_deleted_primary_row`. When it returns > 0
    the gate proceeds to spawn (the whole-repo walk runs the sweep). Scoped to
    the three file-anchored collections (``_RESYNC_PROBE_BASES``), primary
    source only (extra-path rows converge on their own root's walk — B1),
    reachability memoized once per probe run.

    Returns the count (``>= 0``), or ``None`` when undeterminable (Weaviate
    down, prefix unresolvable, a collection unprobeable) — the caller treats
    ``None`` conservatively (never a wrong "nothing to clean up").
    """
    if not project_name or repo_root is None:
        return None
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return None

    reachable_fn = _make_reachability_filter(repo_root)
    # Primary-source scoping — the raw + resolved POSIX forms of the root
    # (mirrors count_stale_rows / the analyzer sweep's B1 scoping). Empty →
    # scoping off (conservative: judge every path-bearing row's reachability).
    primary_sources: Optional[set] = set()
    try:
        primary_sources.add(Path(repo_root).as_posix())
    except Exception:  # noqa: BLE001
        pass
    try:
        primary_sources.add(Path(repo_root).resolve().as_posix())
    except Exception:  # noqa: BLE001
        pass
    if not primary_sources:
        primary_sources = None

    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return None
        total = 0
        for base in _RESYNC_PROBE_BASES:
            coll_name = f"{prefix}_{base}"
            path_prop = _PROBE_PATH_PROP.get(base, "file_path")
            coll, status = _open_collection(client, coll_name, "cleanup-owed")
            if status == _COLL_ABSENT:
                continue
            if status == _COLL_ERROR:
                return None
            # Read the path + project_source (when the class carries it — an
            # absent property 500s the iterator on schema variants, same
            # defensive probe count_stale_rows / the analyzer sweep use).
            read_props = [path_prop]
            want_source = primary_sources is not None
            if want_source:
                try:
                    present = {p.name for p in coll.config.get().properties}
                    if "project_source" in present:
                        read_props.append("project_source")
                    else:
                        want_source = False
                except Exception:  # noqa: BLE001 — probe best-effort
                    want_source = False
            try:
                for obj in _iter_class(
                    coll, "codegraph_resync.count_cleanup_owed_rows",
                    return_properties=read_props,
                ):
                    props = getattr(obj, "properties", None) or {}
                    if is_deleted_primary_row(
                        props,
                        repo_root,
                        path_prop=path_prop,
                        primary_sources=primary_sources if want_source else None,
                        reachable_fn=reachable_fn,
                    ):
                        total += 1
            except Exception as exc:  # noqa: BLE001 — undeterminable
                logger.warning(
                    "codegraph cleanup-owed: scan failed on %s: %s",
                    coll_name, exc,
                )
                # An incomplete scan must never authorise a "nothing to clean"
                # conclusion — return None (conservative).
                return None
        return total


# ── v0.2.73 (M1/M3): metadata backfill for existing rows ─────────────────────
#
# `is_test` (M1) and `doc` (M3) are stamped at analyze time — but the per-file
# skip means rows in unchanged files never self-heal via analysis, and a
# revision bump would be the wrong tool (forces embed COMPUTE for render-only
# props). The right shape is a Weaviate-side `data.update` pass: PATCH
# semantics — no vector touch, no tombstone, no embed.

# Chunked bodies carry a leading `[chunk N/total]\n\n` header — the ONE pattern
# is `codegraph_guards.CODE_CHUNK_HEADER_RE` (the analyzer reads it there too).
from vco_lib.codegraph_guards import CODE_CHUNK_HEADER_RE as _CHUNK_HEADER_RE  # noqa: E402


def _resolve_metadata_helpers():
    """Import the shared `is_test_path` + `_extract_docstring` helpers.

    Both live in `claude_mcp_servers/weaviate_mcp/` (single homes:
    code_ranking / code_truncation). Script-mode children may not have that
    package dir on sys.path — add it from the repo layout before retrying.
    Returns ``(is_test_path | None, extract_docstring | None)``; a missing
    helper soft-degrades its half of the backfill (logged by the caller).
    """
    pkg_dir = Path(__file__).resolve().parent.parent / "claude_mcp_servers"
    if pkg_dir.is_dir() and str(pkg_dir) not in sys.path:
        sys.path.insert(0, str(pkg_dir))
    itp = None
    ext = None
    try:
        from weaviate_mcp.code_ranking import is_test_path as itp  # type: ignore[no-redef]
    except Exception:  # noqa: BLE001 — ships with AG-5's consumer half
        itp = None
    try:
        from weaviate_mcp.code_truncation import _extract_docstring as ext  # type: ignore[no-redef]
    except Exception:  # noqa: BLE001
        ext = None
    return itp, ext


# Per-base config for the backfill: (path property, body property or None).
# CodeModule gets is_test only (its `module_summary` is not a doc source);
# so does CodeAPI (v0.2.102 W6-O, schema edge 8_to_9 adds the property).
_BACKFILL_BASES: dict = {
    "CodeFunction": ("file_path", "function_body"),
    "CodeClass": ("file_path", "class_body"),
    "CodeModule": ("path", None),
    "CodeAPI": ("file_path", None),
}


# ── v0.2.82 (Task 4, user scope-add — overrides plan D3): file_path backfill ──
# for legacy anchor-less CodeAPI / CodeInteraction rows.
#
# WHY (rejecting D3's lazy convergence): pre-v0.2.82 CodeAPI/CodeInteraction
# rows carried NO `file_path`, so the prune anchor-resolution could not reap the
# orphaned rows of a deleted file. Plan D3 accepted "they converge when their
# file next changes". The user rejected that: updating users must get old rows
# migrated to the anchored format automatically. This backfill resolves each
# anchor-less row's `file_path` from its stored REFERENCE to a file-anchored
# collection (which DOES carry file_path/path) and PATCHes it in.
#
# Reference map (VERIFIED against the schema blocks, analyze_code_graph.py
# ~2062-2115 as merged):
#   CodeAPI         → `handler`         → CodeFunction (has `file_path`)
#   CodeInteraction → `source_function` → CodeFunction (has `file_path`)
#                     `source_module`   → CodeModule   (has `path`) — fallback
#
# PATCH-only + content-hash-EXCLUDED: `file_path` is in the analyzer's
# `_CONTENT_HASH_EXCLUDE`, so writing it NEVER perturbs a matched row's content
# hash → ZERO re-writes / re-embeds (a call-count test pins this). Rows whose
# reference is absent/unresolvable are LEFT + counted (conservative: never guess
# an anchor). This is not "legacy support" — it is a metadata migration the
# WP-3 post-build backfill rider runs automatically on every non-root update.
_ANCHOR_BACKFILL_REFS: dict = {
    # base → ordered list of (reference_property, target_path_property). The
    # first reference that resolves to a non-empty path wins.
    "CodeAPI": [("handler", "file_path")],
    "CodeInteraction": [
        ("source_function", "file_path"),
        ("source_module", "path"),
    ],
}


def _backfill_anchor_file_paths(
    client,
    prefix: str,
    *,
    counts: dict,
    is_test_fn=None,
) -> tuple:
    """v0.2.82 (Task 4): PATCH `file_path` onto anchor-less CodeAPI/Interaction
    rows by resolving their stored reference to a file-anchored collection.

    Mutates ``counts`` in place (``{collection_name: rows_updated}``) and returns
    ``(backfilled, unresolvable)`` totals for the machine-readable CLI line.

    Idempotent (rows that already carry a non-empty file_path are skipped by the
    cheap NULL-probe gate); per-collection + per-row soft-fail; NO global
    timeout. A reference read uses ``QueryReference`` with an inline
    ``return_properties=[<target path prop>]`` so the referenced row's path
    arrives with the API/Interaction row in ONE iterator pass. Unresolvable rows
    (no reference, dangling target, target lacks a path) are LEFT + counted.
    """
    backfilled = 0
    unresolvable = 0
    try:
        from weaviate.classes.query import Filter, QueryReference
    except Exception as exc:  # noqa: BLE001
        logger.warning("codegraph anchor-backfill: weaviate query API unavailable: %s", exc)
        return backfilled, unresolvable

    for base, ref_specs in _ANCHOR_BACKFILL_REFS.items():
        coll_name = f"{prefix}_{base}"
        coll, status = _open_collection(client, coll_name, "anchor-backfill")
        if status != _COLL_OK:
            continue  # absent: nothing to anchor; error: already logged
        try:
            # Cheap gate: a collection with no missing-file_path row is skipped
            # entirely (steady-state cost ≈ one point query per collection).
            # `file_path` may not even be a schema property on a pre-rider-a
            # class — probe failure → scan anyway (fail-open toward the work).
            try:
                probe = coll.query.fetch_objects(
                    filters=Filter.by_property("file_path").is_none(True),
                    limit=1,
                )
                if not getattr(probe, "objects", None):
                    counts[coll_name] = 0
                    continue
            except Exception:  # noqa: BLE001 — unindexed / absent prop → scan
                pass

            # One combined reference query per spec: fetch the row + its target's
            # path inline. Build the QueryReference list once.
            query_refs = [
                QueryReference(link_on=ref_prop, return_properties=[target_prop])
                for ref_prop, target_prop in ref_specs
            ]

            # Only when the class DECLARES is_test (edge 8_to_9 / the analyzer's
            # ensure added it): an undeclared property would fail the whole
            # PATCH and lose the anchor with it.
            heal_is_test = False
            if base == "CodeAPI" and is_test_fn is not None:
                try:
                    heal_is_test = "is_test" in {
                        p.name for p in coll.config.get().properties}
                except Exception:  # noqa: BLE001 — unreadable → anchor only
                    heal_is_test = False
            updated = 0
            left = 0
            for obj in _iter_class(
                coll, "codegraph_resync._backfill_anchor_file_paths",
                return_properties=["file_path"],
                return_references=query_refs,
            ):
                props = getattr(obj, "properties", None) or {}
                if props.get("file_path"):
                    continue  # already anchored (idempotent)
                resolved_path = _resolve_anchor_from_refs(obj, ref_specs)
                if not resolved_path:
                    left += 1
                    continue
                patch: dict = {"file_path": resolved_path}
                # v0.2.102 W6-O: CodeAPI's is_test is derived from file_path,
                # so the row anchored here gets it in the same PATCH (the
                # metadata half above ran first and skipped it: no path yet).
                if heal_is_test and is_test_fn is not None:
                    try:
                        patch["is_test"] = bool(is_test_fn(resolved_path))
                    except Exception:  # noqa: BLE001 — heuristic never wedges a patch
                        pass
                try:
                    coll.data.update(uuid=obj.uuid, properties=patch)
                    updated += 1
                except Exception as exc:  # noqa: BLE001 — per-row soft-fail
                    logger.warning(
                        "codegraph anchor-backfill: update failed on %s/%s: %s",
                        coll_name, obj.uuid, exc,
                    )
                    left += 1
            counts[coll_name] = updated
            backfilled += updated
            unresolvable += left
            if updated or left:
                logger.info(
                    "codegraph anchor-backfill: %s — %d anchored, %d unresolvable",
                    coll_name, updated, left,
                )
        except Exception as exc:  # noqa: BLE001 — per-collection soft-fail
            logger.warning("codegraph anchor-backfill: %s failed: %s", coll_name, exc)
    return backfilled, unresolvable


def _resolve_anchor_from_refs(obj, ref_specs) -> str:
    """Resolve the first non-empty target path from a row's references.

    ``obj.references`` is a dict ``{ref_prop: [ref_obj, ...]}`` where each
    ``ref_obj.properties`` carries the inline-fetched target path. Returns the
    first non-empty path in ``ref_specs`` order, or ``""`` when none resolve
    (dangling reference, missing target, target lacks a path). Never raises.
    """
    refs = getattr(obj, "references", None) or {}
    if not isinstance(refs, dict):
        return ""
    for ref_prop, target_prop in ref_specs:
        try:
            targets = refs.get(ref_prop)
            objects = getattr(targets, "objects", None) if targets is not None else None
            if objects is None and isinstance(targets, list):
                objects = targets
            for target in objects or []:
                tprops = getattr(target, "properties", None) or {}
                path = tprops.get(target_prop)
                if path:
                    return str(path)
        except Exception:  # noqa: BLE001 — a bad ref shape → try the next spec
            continue
    return ""


#: Verdicts of :func:`classify_codegraph_orphan` (v0.2.103 R12-F2: the
#: three-way split "never delete a row that is not provably dead" demands).
ANCHOR_VERDICT_ANCHORED = "anchored"
ANCHOR_VERDICT_ORPHAN = "orphan"
ANCHOR_VERDICT_UNKNOWN = "unknown"


def _classify_anchor_from_refs(obj, ref_specs) -> str:
    """R12-F2 / R14-B3: classify an object's inline references into the
    three-way verdict WITHOUT guessing.

    * ANCHORED — some reference target carries a non-empty path: the anchor
      backfill PATCHes ``file_path`` from it; the row is alive.
    * UNKNOWN — the references payload is MISSING (``None`` — a client that
      returned no reference data is indistinguishable from a row we did not
      get to look at, R14-B3: never "provably no references"), a target
      EXISTS but has no path (a live target whose anchor is merely unknown —
      e.g. a legacy CodeFunction that itself predates ``file_path``), or the
      shape is unreadable. NOT provably dead: preserve.
    * ORPHAN — the row has NO reference at all, or every reference it has
      is DANGLING (zero target objects, verified by a query that succeeded).
      Requires a dict payload: an EMPTY dict is a positive "no references";
      ``None`` never is.
    """
    refs = getattr(obj, "references", None)
    if not isinstance(refs, dict):
        return ANCHOR_VERDICT_UNKNOWN
    saw_live_target_without_path = False
    for ref_prop, target_prop in ref_specs:
        try:
            targets = refs.get(ref_prop)
            if targets is None:
                continue  # reference property absent from this row
            objects = getattr(targets, "objects", None)
            if objects is None and isinstance(targets, list):
                objects = targets
            for target in objects or []:
                if (getattr(target, "properties", None) or {}).get(target_prop):
                    return ANCHOR_VERDICT_ANCHORED
            if objects:
                # R12-F2: the target EXISTS but carries no path — uncertain,
                # never a delete authorisation.
                saw_live_target_without_path = True
            # objects empty → dangling reference: counts toward ORPHAN.
        except Exception:  # noqa: BLE001 — unreadable shape → uncertain
            return ANCHOR_VERDICT_UNKNOWN
    if saw_live_target_without_path:
        return ANCHOR_VERDICT_UNKNOWN
    return ANCHOR_VERDICT_ORPHAN


def classify_codegraph_orphan(collection, uuid, base: str = "CodeInteraction") -> str:
    """v0.2.103 (defect 7 / R12-F1,F2): classify ONE row's anchor from its
    stored references — the provability primitive.

    Fetches the row BY UUID with its :data:`_ANCHOR_BACKFILL_REFS` references
    inline (ONE query; the real client validates the uuid — a non-str/UUID
    argument raises, which is exactly the R12-F1 mismatch class) and returns
    :data:`ANCHOR_VERDICT_ANCHORED` / :data:`ANCHOR_VERDICT_ORPHAN` /
    :data:`ANCHOR_VERDICT_UNKNOWN`. A fetch/query failure and a row that is
    concurrently gone both classify UNKNOWN — never a delete authorisation.
    Never raises.
    """
    ref_specs = _ANCHOR_BACKFILL_REFS.get(base) or []
    if not ref_specs:
        return ANCHOR_VERDICT_UNKNOWN
    try:
        from weaviate.classes.query import QueryReference

        obj = collection.query.fetch_object_by_id(
            uuid=uuid,
            return_references=[
                QueryReference(link_on=ref_prop, return_properties=[target_prop])
                for ref_prop, target_prop in ref_specs
            ],
        )
    except Exception as exc:  # noqa: BLE001 — unknown, never an orphan verdict
        logger.debug("codegraph orphan-classify: fetch %s failed: %s", uuid, exc)
        return ANCHOR_VERDICT_UNKNOWN
    if obj is None:
        return ANCHOR_VERDICT_UNKNOWN
    return _classify_anchor_from_refs(obj, ref_specs)


def is_provable_codegraph_orphan(
    collection, uuid, props,
    *,
    project_name: str,
    preserve_sources=None,
    repo_root: Optional[Path] = None,
) -> bool:
    """R12-F3: the ONE predicate both the orphan reaping (the full-walk
    stale prune) and the convergence probe (:func:`count_orphan_interaction_rows`)
    route through — same function, same filters, so the probe can never count
    a row the purge must keep.

    A row is a PROVABLE orphan iff ALL hold:
      * ``file_path`` is empty (unanchored);
      * ``project`` is empty/NULL/this project (the purge's foreign-project
        leave-alone rule);
      * ``project_source`` is not one of ``preserve_sources`` (the refused
        extras the purge preserves) — and, when ``repo_root`` is given, IS a
        primary source (empty, or one of the root's forms). R14-B2: the
        driver-side probe cannot know the per-walk extra set, and the
        consented cleanup walk covers the repo root only — a non-primary
        source's rows converge on their OWN root's walk, so counting them
        would keep the deferral alive with a command that cannot clear it;
      * :func:`classify_codegraph_orphan` says ORPHAN (no reference at all,
        or every reference dangling — F2's narrowed proof).
    Anything else — anchored, live-target-no-path, unknown, filtered out —
    returns False (keep).
    """
    p = props or {}
    if p.get("file_path"):
        return False
    if p.get("project") not in (None, "", project_name):
        return False
    row_source = str(p.get("project_source") or "").strip()
    if row_source:
        if preserve_sources and row_source in preserve_sources:
            return False
        if repo_root is not None:
            primary = primary_sources_for(Path(repo_root)) or set()
            if row_source not in primary:
                return False
    return classify_codegraph_orphan(collection, uuid) == ANCHOR_VERDICT_ORPHAN


def count_orphan_interaction_rows(
    project_name: str,
    *,
    repo_root: Optional[Path] = None,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> Optional[int]:
    """v0.2.103 (defect 7 / R12-F3): count provable-orphan CodeInteraction
    rows through the ONE predicate.

    The immortal residue the v0.2.82 anchor backfill reports as
    "unresolvable": rows written before ``file_path`` existed, with
    ``file_path`` NULL and NO ``source_function``/``source_module``
    reference at all (or only dangling ones — R12-F2's narrowed proof).
    ``count_stale_rows`` classifies pathless rows ``"purgeable"``
    (correctly — no re-walk converges them), so the convergence verdict read
    "0 stale rows" over rows that also survived every prune (each prune keys
    on file_path / the walked file set and preserves anchor-less rows while
    any file was skipped).

    Applies the SAME filters the purge applies (project, refused-extra
    sources — structurally derived when ``repo_root`` is given), so the
    count is exactly what a covering full walk's reaping deletes.

    Returns the count (``>= 0``), or ``None`` when undeterminable (Weaviate
    down / prefix unresolvable / the collection cannot be enumerated) — the
    caller must NOT treat that as zero.
    """
    if not project_name:
        return None
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return None
    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return None
        coll, status = _open_collection(
            client, f"{prefix}_CodeInteraction", "orphan-interaction probe",
        )
        if status == _COLL_ABSENT:
            return 0
        if status == _COLL_ERROR:
            return None
        read_props = ["file_path", "project"]
        try:
            if "project_source" in {
                p.name for p in coll.config.get().properties
            }:
                read_props.append("project_source")
        except Exception:  # noqa: BLE001 — probe best-effort; skip the prop
            pass
        try:
            orphans = 0
            for obj in _iter_class(
                coll, "codegraph_resync.count_orphan_interaction_rows",
                return_properties=read_props,
            ):
                props = getattr(obj, "properties", None) or {}
                if is_provable_codegraph_orphan(
                    coll, str(obj.uuid), props,
                    project_name=project_name, repo_root=repo_root,
                ):
                    orphans += 1
            return orphans
        except Exception as exc:  # noqa: BLE001 — undeterminable, never zero
            logger.warning(
                "codegraph orphan-interaction probe: scan failed: %s", exc
            )
            return None


def _ensure_backfill_schema(client, prefix: str) -> None:
    """v0.2.103 (defect 6): ensure the backfill's target properties exist
    BEFORE the pass probes/patches them — through the ONE property-spec home.

    WHY here (and not "move the backfill after the walk"): the backfill is
    spawned as a detached child that races the analyzer walk, and the walk's
    analyzer is what adds missing properties — so the FIRST backfill after a
    property shipped (``is_test`` via the spec table, ``file_path`` on
    CodeAPI/CodeInteraction) always warned and updated nothing. Moving it
    after the walk would not fix the OTHER caller (the WP-3 post-build
    backfill rider runs on every non-root update with NO walk at all) and
    would serialize a metadata-only pass behind an hours-long walk. Making
    the backfill self-sufficient through ``vco_lib.codegraph_schema`` keeps
    one ensure home and fixes every caller at once.

    Soft-fail (the backfill's own posture): an ensure failure logs and the
    run continues — the per-collection halves then soft-degrade exactly as
    they did pre-fix on a genuinely un-ensurable class.
    """
    try:
        _ensure_spec_props(client, prefix)
    except _PropertyEnsureError as exc:
        logger.warning(
            "codegraph backfill: property ensure failed on %s: %s "
            "(continuing; the affected halves soft-degrade)", exc.class_name, exc,
        )
    except Exception as exc:  # noqa: BLE001 — never wedge the backfill on ensure
        logger.warning("codegraph backfill: property ensure unavailable: %s", exc)
    try:
        _ensure_file_path_props(client, prefix)
    except Exception as exc:  # noqa: BLE001 — soft-fail per class inside; belt
        logger.warning("codegraph backfill: file_path ensure unavailable: %s", exc)


def backfill_codegraph_metadata(
    project_name: str,
    *,
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> dict:
    """One-shot `data.update` backfill of `is_test` (+`doc` for F/C rows).

    Idempotent + resumable by construction (already-populated rows are
    skipped); NO global timeout; per-collection AND per-row soft-fail.
    Gated by a cheap probe: a collection with no NULL-`is_test` row is
    skipped entirely (steady-state cost ≈ 3 point queries). Returns
    ``{collection_name: rows_updated}``.

    doc rules (M3): only when the stored doc is empty AND the row is the
    canonical chunk (chunk_num 0/None — the docstring lives at the entity
    head); the `[chunk N/total]` header is stripped before extraction; an
    empty extract → no write (docstring-less function, re-probed next run
    at the cost of one iterator row). is_test rules (M1): only when stored
    is NULL and a path is present (fail-safe: no path → leave NULL, the
    query-time derive treats it as not-a-test).

    v0.2.103 (defect 6): ensures the schema first (:func:`_ensure_backfill_schema`)
    — an old-schema collection no longer fails the whole pass on a missing
    ``is_test`` / ``file_path`` property.
    """
    counts: dict = {}
    if not project_name:
        return counts
    prefix = _collection_prefix(project_name)
    if prefix is None:
        return counts

    is_test_fn, extract_fn = _resolve_metadata_helpers()
    if is_test_fn is None:
        logger.warning(
            "codegraph backfill: is_test_path unavailable — is_test half skipped"
        )
    if extract_fn is None:
        logger.warning(
            "codegraph backfill: _extract_docstring unavailable — doc half skipped"
        )
    # NOTE (v0.2.82 Task 4): the anchor `file_path` backfill for CodeAPI/
    # CodeInteraction is INDEPENDENT of the is_test/doc helpers, so we do NOT
    # early-return when both are None — the client is still opened and the
    # anchor pass still runs. Only when BOTH the metadata helpers are absent do
    # we skip the metadata loop (via the per-half `is not None` guards below).

    with _probe_client(client, weaviate_url, grpc_port) as client:
        if client is None:
            return counts
        # v0.2.103 (defect 6): properties first — the probes/patches below
        # 422 on a class that lacks them (the walk adds them too late).
        _ensure_backfill_schema(client, prefix)
        try:
            from weaviate.classes.query import Filter
        except Exception as exc:  # noqa: BLE001
            logger.warning("codegraph backfill: Filter unavailable: %s", exc)
            return counts

        _run_metadata_half = is_test_fn is not None or extract_fn is not None
        for base, (path_prop, body_prop) in (
            _BACKFILL_BASES.items() if _run_metadata_half else []
        ):
            coll_name = f"{prefix}_{base}"
            coll, status = _open_collection(client, coll_name, "backfill")
            if status != _COLL_OK:
                continue  # absent: nothing to backfill; error: already logged
            try:
                # Cheap gate: fully-populated collections skip the scan.
                # Probe failure (e.g. IsNull unindexed) → scan anyway
                # (fail-open toward doing the work).
                try:
                    probe = coll.query.fetch_objects(
                        filters=Filter.by_property("is_test").is_none(True),
                        limit=1,
                    )
                    if not getattr(probe, "objects", None):
                        counts[coll_name] = 0
                        continue
                except Exception:  # noqa: BLE001
                    pass

                return_props = [path_prop, "is_test"]
                if body_prop and extract_fn is not None:
                    return_props += [body_prop, "doc", "language", "chunk_num"]

                updated = 0
                for obj in _iter_class(
                    coll, "codegraph_resync.backfill_metadata",
                    return_properties=return_props,
                ):
                    p = getattr(obj, "properties", None) or {}
                    new_props: dict = {}

                    if is_test_fn is not None and p.get("is_test") is None:
                        path_val = p.get(path_prop) or ""
                        if path_val:
                            try:
                                new_props["is_test"] = bool(is_test_fn(path_val))
                            except Exception:  # noqa: BLE001
                                pass

                    if (
                        body_prop
                        and extract_fn is not None
                        and not p.get("doc")
                        and p.get("chunk_num") in (0, None)
                    ):
                        body = p.get(body_prop) or ""
                        if body:
                            try:
                                doc = extract_fn(
                                    _CHUNK_HEADER_RE.sub("", body, count=1),
                                    str(p.get("language") or "python"),
                                )
                                if doc:
                                    new_props["doc"] = doc[:2000]
                            except Exception:  # noqa: BLE001
                                pass

                    if not new_props:
                        continue
                    try:
                        coll.data.update(uuid=obj.uuid, properties=new_props)
                        updated += 1
                    except Exception as exc:  # noqa: BLE001 — per-row soft-fail
                        logger.warning(
                            "codegraph backfill: update failed on %s/%s: %s",
                            coll_name, obj.uuid, exc,
                        )
                counts[coll_name] = updated
                if updated:
                    logger.info(
                        "codegraph backfill: %s — %d row(s) updated",
                        coll_name, updated,
                    )
            except Exception as exc:  # noqa: BLE001 — per-collection soft-fail
                logger.warning("codegraph backfill: %s failed: %s", coll_name, exc)

        # v0.2.82 (Task 4): anchor `file_path` onto legacy CodeAPI/Interaction
        # rows from their stored reference to a file-anchored collection. Runs
        # unconditionally (independent of the is_test/doc helpers). The two
        # totals are surfaced under reserved summary keys the CLI prints as a
        # machine-readable line.
        anchored, unresolvable = _backfill_anchor_file_paths(
            client, prefix, counts=counts, is_test_fn=is_test_fn,
        )
        counts["_file_path_backfilled"] = anchored
        counts["_file_path_unresolvable"] = unresolvable
        return counts


@dataclass
class ResyncTriggerResult:
    """Outcome of a resync-trigger attempt. Never raises; the caller inspects
    ``status`` to decide whether to record a deferral.

    ``status`` is one of:
      * ``"launched"``   — a background analyze was spawned (``pid`` is set).
      * ``"deferred"``   — the code-embed service was down, OR (v0.2.96 WP-3)
                            it is live but built from stale source;
                            ``deferral`` carries a :class:`DeferralEntry`
                            (when the type is available) for the caller to
                            record. Nothing was spawned.
      * ``"skipped"``    — a precondition wasn't met (analyzer/python missing,
                            no project name). Soft no-op; ``message`` explains.
      * ``"failed"``     — v0.2.94: the resolved interpreter cannot import what
                            the detached child needs (``vco_lib`` / ``weaviate``),
                            so NOTHING was spawned. Distinct from ``skipped``
                            because it is a BROKEN install, not a precondition
                            we chose not to meet — the caller surfaces it as a
                            warning rather than folding it into "ok".
      * ``"not_owed"``   — R-6 (v0.2.73): the owed-probe POSITIVELY confirmed
                            zero stale rows — no work owed, nothing spawned.
                            The caller may resolve a pending
                            ``codegraph_embed_resync_pending`` deferral.
    """

    status: str
    message: str = ""
    pid: Optional[int] = None
    deferral: Optional[object] = None


def report_trigger_result(
    result: ResyncTriggerResult,
    project_name: str,
    deferral_report,
    log_event,
    folder: Optional[Path] = None,
) -> None:
    """Surface a :func:`spawn_background_resync` outcome (v0.2.96 M-2).

    Moved VERBATIM out of install.py's ``_trigger_codegraph_embed_resync``
    shim — the install line ratchet answered by EXTRACTION, per its own rule
    ("put the new logic in a vco_lib module"), so the M-2 exposure thin call
    fits without an upward re-pin.  Owns the update-output prints, the
    install event-log rows, and the ledger's two moves:
    ``mark_resolved("codegraph_embed_resync_pending")`` on a POSITIVE
    ``not_owed`` (R-6: the ONLY clearing path that deliberately FOREIGN
    (A-2) entry has — explicit positive confirmation, never
    drop-when-absent) and ``add_entry(result.deferral)`` on ``deferred``.

    ``log_event`` is install.py's ``_log_install_event(step, level, msg)``,
    passed IN rather than imported so the event vocabulary stays
    install.py's.  Soft-fail throughout, exactly as the shim was.

    ``folder`` (v0.2.104) is the ledger's folder: when given, a ``not_owed``
    clear of an entry that WAS present also closes that condition's retry
    episode (:func:`vco_lib.deferral_retry.record_episode_end`), so a later
    occurrence is not reported as already capped by this one's attempts.
    """
    def _log(level: str, msg: str) -> None:
        try:
            log_event("codegraph_resync", level, msg)
        except Exception:  # noqa: BLE001 — logging never gates
            logger.debug("resync trigger: log_event failed for: %s", msg)

    if result.status == "launched":
        print(f"  → code-graph resync (P7) launched in background (pid {result.pid})")
        _log("ok", f"background resync launched for {project_name} (pid {result.pid})")
    elif result.status == "not_owed":
        print("  → code-graph resync not owed (all rows at current embed revision)")
        try:
            if folder is not None and deferral_report.has_condition(_CONDITION_ID):
                from vco_lib.deferral_retry import record_episode_end

                record_episode_end(Path(folder), _CONDITION_ID,
                                   "update probe: no resync owed")
            deferral_report.mark_resolved(_CONDITION_ID)
        except Exception as exc:  # noqa: BLE001
            _log("warn", f"could not resolve resync deferral: {exc}")
        _log("ok", f"no resync owed for {project_name}: {result.message}")
    elif result.status == "deferred":
        print(f"  ! code-graph resync deferred: {result.message}")
        if result.deferral is not None:
            try:
                deferral_report.add_entry(result.deferral)
            except Exception as exc:  # noqa: BLE001
                _log("warn", f"could not record resync deferral: {exc}")
        _log("warn", f"resync deferred for {project_name}: {result.message}")
    else:  # skipped / failed
        _log("warn", f"resync skipped for {project_name}: {result.message}")


def trigger_update_resync(root: Path, project_name: str, deferral_report, log_event) -> None:
    """The update's code-graph resync, start to finish (v0.2.104 extraction).

    Moved out of install.py's ``_trigger_codegraph_embed_resync`` shim so the
    v0.2.104 additions (the starting-backend wait, the ledger folder) did not
    grow the mega-file: resolve the root venv python (has weaviate-client +
    vco_lib, so the spawned analyzer can import its deps; ``None`` falls back
    to the spawner's own resolver ladder), launch :func:`spawn_background_resync`
    with ``wait_for_starting_backend=True`` (the same update may just have
    restarted the code_embed container — a running-but-silent service is
    waited for, not deferred on), then :func:`report_trigger_result` with
    ``root`` as the ledger folder. ``log_event`` is install.py's
    ``_log_install_event(step, level, msg)``. Soft-fail: an error becomes a
    log line, never a crash — the resync is a best-effort refresh.
    """
    try:
        from vco_lib.python_exe import resolve_root_venv_python

        venv_py = resolve_root_venv_python(root)
        result = spawn_background_resync(
            root, project_name,
            python_exe=str(venv_py) if venv_py is not None else None,
            wait_for_starting_backend=True,
        )
    except Exception as exc:  # noqa: BLE001 — never crash the update
        try:
            log_event("codegraph_resync", "warn", f"codegraph resync trigger raised: {exc}")
        except Exception:  # noqa: BLE001 — logging never gates
            logger.debug("resync trigger: log_event failed: %s", exc)
        return
    report_trigger_result(result, project_name, deferral_report, log_event, root)


def code_embed_service_healthy(
    code_embed_url: Optional[str] = None,
    *,
    timeout: float = 2.0,
) -> bool:
    """Return True iff the code-embedding service answers ``/health`` < 400.

    Resolution order for the base URL: explicit arg → ``CODE_EMBED_SERVICE_URL``
    env → ``CODE_EMBED_URL`` (the v0.2.97 client alias) →
    ``http://127.0.0.1:<CODE_EMBED_PORT|11440>``, resolved by the ONE
    shared home ``vco_lib.code_embed_image.service_base_url`` (v0.2.92 R2 —
    this order was previously inlined here and twice in
    ``vco_lib/embedding_service.py``). Never raises — any failure (connection
    refused, timeout, DNS) returns False so the caller degrades to the
    deferral path rather than crashing the update.
    """
    from vco_lib.code_embed_image import service_base_url

    base = service_base_url(code_embed_url)
    health = base if base.endswith("/health") else f"{base}/health"
    try:
        resp = open_url(health, timeout=timeout)
        return resp.status < 400
    except Exception:  # noqa: BLE001 — unreachable service → not healthy
        return False


def _walk_code_models(project_name: Optional[str]) -> "list[str]":
    """The models the project's walk embeds with: the write target plus the
    record carried during a fill (``vco_lib.code_embed_model``). ``[]`` when
    unresolvable."""
    try:
        from vco_lib.code_embed_model import resolve_code_model

        res = resolve_code_model(codegraph_prefix=project_name, role="write")
        return [m for m in (res.model, res.carry) if m]
    except Exception as exc:  # noqa: BLE001 — unresolvable → the legacy probe
        logger.info("codegraph resync: code model unresolvable (%s)", exc)
        return []


def walk_uses_container(project_name: Optional[str]) -> bool:
    """Does the project's walk embed through the code_embed container? (A
    walk whose models cannot be resolved is assumed to — the pre-W6-B2
    behaviour, so the stale-image gate is never skipped on a guess.)"""
    from vco_lib.code_embed_serving import CODE_SERVED_BY_CONTAINER, code_serving_backend

    models = _walk_code_models(project_name)
    return not models or any(
        code_serving_backend(m) == CODE_SERVED_BY_CONTAINER for m in models)


def code_backend_down(
    project_name: Optional[str], code_embed_url: Optional[str] = None,
) -> "tuple[Optional[str], bool]":
    """``(label, container_used)`` — see :func:`_code_backend_down_service`."""
    down, container_used, _service = _code_backend_down_service(project_name, code_embed_url)
    return down, container_used


def _code_backend_down_service(
    project_name: Optional[str], code_embed_url: Optional[str] = None,
) -> "tuple[Optional[str], bool, Optional[str]]":
    """``(label, container_used, service)``: ``service`` is the container
    service (``code_embed`` / ``ollama``, the :mod:`vco_lib.containers` keys)
    whose backend did NOT ANSWER — ``None`` when all answer, or when the
    backend answered and refused for another reason (a model not pulled: no
    restart is in flight, so nothing is worth waiting for).

    ``(label, container_used)``: ``label`` names the embedding backend the
    project's walk needs that does not answer (None when all do);
    ``container_used`` says whether that walk embeds through the code_embed
    container (the stale-image gate applies only then).

    v0.2.102 W6-B2 final round (review F2): serving follows the model
    (``vco_lib.code_embed_serving``) — a jina / qwen3 graph is embedded by
    Ollama (probed for the model), CodeSage by the container, an OpenAI model
    by OpenAI (its consent gate lives in the resolver; no probe). Pre-fix this
    gate probed the container for every graph, so on a CPU-only host — where
    no container exists — a fill or resync could never run. The models are
    the walk's write models (the target plus the record carried during a
    fill); an unresolvable model keeps the pre-W6-B2 container probe."""
    from vco_lib.code_embed_serving import (
        CODE_SERVED_BY_CONTAINER,
        CODE_SERVED_BY_OPENAI,
        code_serving_backend,
    )

    models = _walk_code_models(project_name)
    if not models:
        if code_embed_service_healthy(code_embed_url):
            return None, True, None
        return f"code-embed service (:{DEFAULT_CODE_EMBED_PORT})", True, "code_embed"
    container_used = False
    for model in models:
        serving = code_serving_backend(model)
        if serving == CODE_SERVED_BY_CONTAINER:
            container_used = True
            if not code_embed_service_healthy(code_embed_url):
                return (f"the code_embed container (:{DEFAULT_CODE_EMBED_PORT}) serving "
                        f"{model}"), True, "code_embed"
        elif serving == CODE_SERVED_BY_OPENAI:
            continue
        else:
            from vco_lib import local_models_ops
            from vco_lib.local_model_server.endpoint import base_url

            base = base_url()
            try:
                _present, missing = local_models_ops.verify_present(base, [model])
            except Exception:  # noqa: BLE001 — Ollama down / bad body
                return (f"the local model server at {base} (serving {model})",
                        container_used, "local_models")
            if missing:
                return (f"the local model server at {base} (model {model} not present)",
                        container_used, None)
    return None, container_used, None


def _service_row(service: str) -> Any:
    """This machine's ``service_endpoints`` row for ``service``, or ``None``
    (no launcher DB / no row / unreadable — the caller falls back to the
    canonical container names). Never raises."""
    try:
        from vco_lib import service_endpoints

        return service_endpoints.load_rows().get(service)
    except Exception:  # noqa: BLE001 — an unreadable registry is "no row"
        return None


def _backend_container_running(service: str) -> bool:
    """True only when the container serving ``service`` positively EXISTS and
    is RUNNING — the one state in which a backend that does not answer is
    still starting (a model loading after a (re)start), so waiting can help.
    Absent, stopped, no runtime, or unreadable → False (conservative: no wait,
    the caller defers exactly as before). Read-only; never raises.

    The container is the one the machine's ``service_endpoints`` row names
    (W4R-11: an adopted/renamed container is the service, a canonical-named
    leftover beside it is not), through the shared
    :func:`vco_lib.local_models_ops.service_container_run`; with no row (no
    launcher DB, unreadable registry) it falls back to the canonical-first
    lookup."""
    try:
        from vco_lib import containers as _containers
        from vco_lib.local_models_ops import service_container_run

        runtime = _containers.installed_runtime()
        if not runtime:
            return False
        state = service_container_run(
            Path(__file__).resolve().parent.parent, runtime, service, _service_row(service),
        )
        return bool(state is not None and state.exists and state.running)
    except Exception as exc:  # noqa: BLE001 — a probe never gates the update
        logger.info("codegraph resync: container state of %s unreadable (%s)", service, exc)
        return False


def code_backend_down_waiting(
    project_name: Optional[str], code_embed_url: Optional[str] = None,
) -> "tuple[Optional[str], bool]":
    """:func:`code_backend_down`, but a backend whose container is RUNNING and
    not answering yet is WAITED for before it is called down.

    v0.2.104 (field 2026-10-16): a GUI update restarted the code_embed
    container and, five seconds later, the update's resync probed ``/health``
    once, found the model still loading, and deferred
    ``codegraph_embed_resync_pending`` for work that could have run a minute
    later. The wait is the shared transient policy's BATCH refusal bound
    (:func:`vco_lib.retry_after.wait_until_reachable`, ``interactive=False``
    — ``VCO_EMBED_503_TOLERANCE_SECS``, long by design so slow machines
    finish loading), applied to this ONE wait — never a global install
    timeout. A container that is absent or stopped is not starting, so it
    is not waited for: the answer is the instant probe's, as before."""
    down, container_used, service = _code_backend_down_service(project_name, code_embed_url)
    if down is None or service is None or not _backend_container_running(service):
        return down, container_used
    from vco_lib.retry_after import resolve_refused_tolerance, wait_until_reachable

    print(f"  → {down} is not answering yet but its container is running (starting "
          f"up?) — waiting up to {resolve_refused_tolerance(interactive=False):.0f}s "
          "before deferring the code-graph resync", flush=True)
    latest: "dict[str, tuple[Optional[str], bool]]" = {}

    def _answers() -> bool:
        label, used, _svc = _code_backend_down_service(project_name, code_embed_url)
        latest["state"] = (label, used)
        return label is None

    wait_until_reachable(_answers, interactive=False, log=logger)
    return latest.get("state", (down, container_used))


def code_embed_image_verdict(
    repo_root: "Path | str | None",
    code_embed_url: Optional[str] = None,
) -> str:
    """v0.2.96 (WP-3, register issue 8): the code-embed IMAGE-freshness verdict.

    ONE home for the verdict every resync path must pass — the install
    trigger (:func:`spawn_background_resync`), the R-7 driver
    (:func:`run_resync_and_verify`, which is also what the deferral
    auto-retry and the manual ``--run-resync`` entry point execute), and the
    deferral-retry dispatcher (``vco_lib.deferral_retry``). Before this
    helper the ordering constraint "never embed through a stale image"
    existed only as prose in the remedy text; the 2026-09-20 update pushed
    3 156 embed requests through exactly such a service.

    Functional reuse of ``vco_lib.code_embed_image`` — the same
    :func:`~vco_lib.code_embed_image.image_state` call the doctor and the
    installer's compose-up make, never a shell-out. Verdict tokens are that
    module's ``CURRENT`` / ``STALE`` / ``UNKNOWN`` (the CLI's 0/1/2):

    * ``stale`` — ``/health`` without the ``source_sha`` KEY (a
      pre-v0.2.92 image, the population that still truncates over-window
      input silently at HTTP 200) or a digest mismatch against the source
      this checkout would build;
    * ``unknown`` — could not look (see below); callers keep their
      conservative self-degrade behavior;
    * ``current`` — positive digest match; the walk may embed.

    A tree with no service source (per-project installs bundle no
    ``claude_mcp_servers/code_embedding_service``) is judged against the
    INSTALL root instead — v0.2.96 ship-gate MAJOR-2. The machine runs
    exactly ONE code-embed service, built from the install root's source, so
    "this tree cannot say" is not the same fact as "nothing can say": every
    enforcement point below passes a PROJECT folder (the driver's
    ``repo_root``, the spawn's, the deferral dispatcher's ``ctx.folder``),
    and short-circuiting all of them to ``unknown`` left the gate INERT on
    exactly the bundle path the register's issue 8 happened on, with the
    protection live only for the orchestrator root. This mirrors the probe
    :func:`_maybe_run_exposure_heal` already makes — one home for the
    question "which tree's source decides the machine's image freshness",
    so the heal cannot be stricter than the gate protecting it.

    When NEITHER tree carries the source (no install root resolves, or the
    clone is pruned) the ``/health`` payload still decides on its own: a
    missing ``source_sha`` KEY is positive, digest-free evidence of a
    pre-v0.2.92 image (WP-3 judgment call 3, resolved 2026-09-22 — that arm
    used to sit below the "nothing to compare" one and was unreachable
    without a checkout digest). An image that DOES report a digest is
    ``unknown`` there, because comparing is the only way to tell a current
    one from an older post-v0.2.92 one. ``VCT_CODE_EMBED_BUILD_CONTEXT``
    names the source directly, so it keeps ``repo_root`` as the probe root
    by definition.

    ``repo_root=None`` — a caller that named no tree at all — stays
    ``unknown`` without contacting anything.

    Never raises — any failure is ``unknown``, and ``unknown`` never gates.
    """
    try:
        from vco_lib.code_embed_image import (
            image_state,
            install_root_with_service_source,
            service_source_dir,
        )
    except Exception:  # noqa: BLE001 — broken install ⇒ could-not-look
        return _UNKNOWN_VERDICT
    try:
        if repo_root is None:
            return _UNKNOWN_VERDICT
        root = Path(repo_root)
        if (
            not os.environ.get("VCT_CODE_EMBED_BUILD_CONTEXT", "").strip()
            and service_source_dir(root) is None
        ):
            root = install_root_with_service_source() or root
        return image_state(root, url=code_embed_url).verdict
    except Exception:  # noqa: BLE001 — a failed probe is unknown, never a crash
        return _UNKNOWN_VERDICT


def _resync_log_path(project_name: str) -> Optional[Path]:
    """R-5 (RT-2): per-spawn log file for the detached resync children.

    ``<vct_root_dir>/logs/resync-<project>-<ts>-<ns>-<pid>-<random>.log``. Pre-fix the
    children's stdout/stderr went to DEVNULL — a walk that died at 40% left NO
    record anywhere ("soft-fail into a void"). Returns ``None`` when the path
    cannot be prepared (caller then degrades to DEVNULL rather than blocking
    the spawn — but logs that degradation).

    v0.2.105 fix round: the name must be unique PER SPAWN. A one-second
    timestamp plus the append-mode open let a second spawn reuse — and append
    to — the first run's file, so the post-walk reader
    (:func:`vco_lib.codegraph_analyzer_outcome.log_says_analysis_skipped`)
    could find a PREVIOUS run's "analysis skipped" line and refuse a walk
    that actually ran. The nanosecond stamp + pid make the file belong to
    exactly one spawn; v0.2.113 adds random bytes, because the Windows clock
    does not tick between two spawns that follow each other closely.
    """
    try:
        from vco_lib.paths import vct_root_dir

        logs_dir = vct_root_dir() / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", project_name or "project")
        ts = time.strftime("%Y%m%d-%H%M%S")
        uniq = f"{time.time_ns() % 1_000_000_000:09d}-{os.getpid()}-{os.urandom(3).hex()}"
        return logs_dir / f"resync-{safe}-{ts}-{uniq}.log"
    except Exception as exc:  # noqa: BLE001 — logging must not block the spawn
        logger.warning("codegraph resync: cannot prepare log path: %s", exc)
        return None


def _resolve_analyzer(repo_root: Path) -> Optional[Path]:
    """Locate ``analyze_code_graph.py``. Prefers the shipped project copy under
    ``.claude/scripts/`` (what user projects run), falls back to the source
    template. Returns None when neither exists (soft-skip)."""
    candidates = [
        repo_root / ".claude" / "scripts" / "analyze_code_graph.py",
        repo_root / "templates" / "scripts" / "analyze_code_graph.py",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def build_resync_deferral(
    project_name: str,
    command_to_apply: str,
    *,
    backend: str = "",
) -> Optional["_DeferralEntryT"]:
    """Construct the ``codegraph_embed_resync_pending`` :class:`DeferralEntry`.

    Returns None when ``DeferralEntry`` is unavailable (isolated import) so the
    caller can still branch on a falsy value without a hard dependency.
    """
    if DeferralEntry is None:
        return None
    return DeferralEntry(
        condition_id=_CONDITION_ID,
        title="Code-graph re-embed pending (chunking revision changed)",
        detected=(
            "{backend} was unreachable during "
            "--update, so the revision-gated code-graph resync for project "
            "'{proj}' could not run. About 7-9% of functions/classes were "
            "embedded under the pre-chunking scheme and need re-embedding so "
            "their over-budget tails become searchable.".format(
                backend=(backend[:1].upper() + backend[1:]) if backend else
                f"The code-embedding service (:{DEFAULT_CODE_EMBED_PORT})",
                proj=project_name,
            )
        ),
        why_deferred=(
            "A per-object re-embed needs the embedding backend that serves "
            "this graph's model running; "
            "launching the analyze now would fail every embed. The resync is "
            "resumable — re-running it once the service is up re-embeds only "
            "the stale rows (revision mismatch) and skips everything already "
            "current, so it is safe and cheap to defer."
        ),
        command_to_apply=command_to_apply,
        severity="warning",
        kg_node_refs=[],
    )


def build_backend_down_deferral(
    project_name: str,
    command_to_apply: str,
    *,
    backend: str = "",
) -> Optional["_DeferralEntryT"]:
    """v0.2.105 (fix round): the DRIVER-TIME flavour of
    ``codegraph_embed_resync_pending``.

    Same condition id and ledger discipline as :func:`build_resync_deferral`
    (deliberately NO new id: the registry row, the retry handler and every
    clear-probe already exist for ``_CONDITION_ID``, and the ledger is
    last-write-wins per condition id). The TEXT differs because the
    update-time wording would be FALSE here: the resync driver refused (or
    the analyzer soft-skipped) at driver time — a manual ``--run-resync``,
    the deferral retry, or a backend that went down mid-spawn — so nothing
    was "unreachable during --update" and no pre-chunking claim applies
    (review LOW: misleading deferral text). Fields are single-line (A-3,
    same constraint as every flavour).
    """
    if DeferralEntry is None:
        return None
    return DeferralEntry(
        condition_id=_CONDITION_ID,
        title="Code-graph re-embed pending (embedding backend unreachable)",
        detected=(
            "{backend} was unreachable when the code-graph resync ran (not "
            "during an update), so the walk was refused or skipped and "
            "nothing was re-embedded for project '{proj}'.".format(
                backend=(backend[:1].upper() + backend[1:]) if backend else
                f"The code-embedding service (:{DEFAULT_CODE_EMBED_PORT})",
                proj=project_name,
            )
        ),
        why_deferred=(
            "A per-object re-embed needs the embedding backend that serves "
            "this graph's model running; launching the analyze now would "
            "fail every embed. The resync is resumable — re-running it once "
            "the service is up re-embeds only the stale rows (revision "
            "mismatch) and skips everything already current — and the "
            "automatic deferral retry re-runs it once the backend answers."
        ),
        command_to_apply=command_to_apply,
        severity="warning",
        kg_node_refs=[],
    )


def build_stale_image_deferral(
    project_name: str,
    command_to_apply: str,
) -> Optional["_DeferralEntryT"]:
    """v0.2.96 (WP-3): the STALE-IMAGE flavour of ``codegraph_embed_resync_pending``.

    Same condition id as the service-down flavour (:func:`build_resync_deferral`)
    — deliberately NO new id: the registry row, the retry handler and every
    clear-probe already exist for ``_CONDITION_ID``, and the ledger is
    last-write-wins per condition id, so whichever path last saw the machine
    refreshes the one entry. The field text is what differs, because the two
    flavours tell the user to do OPPOSITE things: service-down says "bring the
    service up, then re-run"; stale-image says "rebuild the image FIRST" —
    re-running the resync now is the one action that makes things worse
    (register issue 8: silent truncation at HTTP 200, vectors corrupted while
    every exit code reads success).

    Fields are single-line — the Markdown round-trip truncates multi-line
    values (A-3, same constraint as ``build_unconverged_deferral``).
    """
    if DeferralEntry is None:
        return None
    return DeferralEntry(
        condition_id=_CONDITION_ID,
        title="Code-graph re-embed pending (code-embed image is stale)",
        detected=(
            "The running code-embedding service (:{port}) is built from "
            "OLDER source than this checkout. The revision-gated code-graph "
            "resync for project '{proj}' was REFUSED: embedding through a "
            "stale image silently truncates over-window input at HTTP 200, "
            "corrupting the vectors it writes. Run `python -m "
            "vco_lib.code_embed_image` for the digest evidence.".format(
                port=DEFAULT_CODE_EMBED_PORT, proj=project_name
            )
        ),
        why_deferred=(
            "Ordering constraint (register issue 8, 2026-09-20): the image "
            "must be REBUILT before any code-graph walk re-embeds through "
            "it — a walk now would truncate vectors while reporting "
            "success. Once the image is current the resync re-embeds only "
            "the stale rows and skips everything already current, so "
            "deferring is safe and cheap."
        ),
        command_to_apply=command_to_apply,
        severity="warning",
        kg_node_refs=[],
    )


def driver_argv(
    python: str,
    repo_root: Path,
    analyzer: Path,
    project_name: str,
    *,
    index_dot_claude: bool = True,
    force_rewalk: bool = False,
    prune_stale: bool = False,
) -> "list[str]":
    """The R-7 resync DRIVER's argv — ONE home for the detached spawn AND
    every ``codegraph_embed_resync_pending`` entry's printed command.

    v0.2.104 (G5): the entries used to print the bare analyzer
    (``analyze_code_graph.py <root> --project <name>``). That walk re-embeds
    the stale rows, but nothing in it clears this condition — the driver's
    post-walk probe is the clear (:func:`_resolve_persisted_resync_deferral`
    on a positive zero) — so a user who ran the printed command successfully
    still found the entry in UPDATE_DEFERRED.md. The driver runs the same
    analyzer walk, then re-probes and clears. ``-m`` with the resolved venv
    interpreter imports ``vco_lib`` from any cwd.
    """
    argv = [
        str(python), "-m", "vco_lib.codegraph_resync", "--run-resync",
        "--project", project_name,
        "--repo-root", str(repo_root),
        "--analyzer", str(analyzer),
    ]
    # P1b-1 (v0.2.75): forward the `.claude` decision so the driver's
    # post-walk verify probe classifies with the SAME gate as the spawn's
    # owed-probe (otherwise spawn says "owed" / verify says "converged" —
    # or vice versa — for `.claude/**` rows on user projects).
    if index_dot_claude:
        argv.append("--index-dot-claude")
    if prune_stale:
        argv.append("--prune-stale")
    # v0.2.92: forwarded to the driver, which forwards it to the analyzer.
    if force_rewalk:
        argv.append("--force-rewalk")
    return argv


def driver_resume_command(
    python: str,
    repo_root: Path,
    analyzer: Path,
    project_name: str,
    *,
    index_dot_claude: bool = True,
    force_rewalk: bool = False,
) -> str:
    """:func:`driver_argv`, quoted on one line for the shell the user holds
    (R-5 rider: the command lands verbatim in UPDATE_DEFERRED.md and must
    survive spaces; :func:`vco_lib.remedy_shell.command_line` — POSIX
    ``shlex``, Windows double quotes, since ``cmd.exe`` does not read single
    quotes).

    Deliberately NO ``prune_stale`` parameter (R1 L2): this line is the
    recovery for ``codegraph_embed_resync_pending``, and ``--prune-stale``
    DELETES the rows of files a walk did not visit — exactly the rows an
    unconverged walk leaves behind. A printed command is shipped code, so a
    run that was started with ``--prune-stale`` still prints the plain
    driver; the orphan-interactions entry prints its OWN targeted cleanup
    line (:func:`orphan_cleanup_command`) for the one condition that needs
    it."""
    from vco_lib.remedy_shell import command_line

    return command_line(driver_argv(
        python, repo_root, analyzer, project_name,
        index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
    ))


def orphan_cleanup_command(project_name: str, repo_root: "Path | str") -> str:
    """v0.2.105 (prune lane): the ONE line the
    ``codegraph_orphan_interactions_pending`` entry prints as its remedy.

    The pre-v0.2.105 remedy was the driver's ``--prune-stale`` form — a
    whole-walk stale prune whose visit covered the repo root only, so it
    deleted every ENABLED extra code folder's rows together with the
    orphans (the 2026-10-29 incident: 33,464 rows pruned where 727 were
    expected, and nothing re-added them). The targeted mode
    (:func:`vco_lib.codegraph_source_purge.prune_orphan_interactions`)
    deletes ONLY the provably-dead unanchored rows the detection counted,
    never a row of an extra code folder, and clears its own ledger entry on
    a clean pass.
    """
    from vco_lib.remedy_shell import command_line

    return command_line([
        _python_exe.resolve_or_current(), "-m", "vco_lib.codegraph_resync",
        "--prune-orphan-interactions", "--project", project_name,
        "--repo-root", str(repo_root),
    ])


def _stale_image_resume_command(resync: str) -> str:
    """The manual recovery line the stale-image entry prints (single-line).

    Rebuild FIRST (``install.py --update`` is what rebuilds the image on an
    ordinary install), resync SECOND — the ordering is the whole point of
    the entry, so the command must not read as one optional step. ``resync``
    is :func:`driver_resume_command` (pre-v0.2.104 this line built its own
    driver command with a bare ``python`` and no ``--analyzer``, which the
    driver rejects with exit 2).
    """
    return (
        "python install.py --update  # 1) rebuilds the code_embed image; "
        f"2) THEN re-run the resync: {resync}"
    )


def _record_stale_image_deferral(
    repo_root: Path, project_name: str, resync_cmd: str,
) -> None:
    """Persist/refresh the stale-image entry in the driver's own ledger write.

    Read-merge-write through the ONE emitter home (``vco_lib.deferral_emit``),
    same as :func:`_record_unconverged_deferral` — foreign entries preserved.
    Soft-fail: a ledger write failure logs; it must not crash the driver
    (the refusal itself already happened and was printed).
    """
    try:
        entry = build_stale_image_deferral(
            project_name, _stale_image_resume_command(resync_cmd),
        )
        if entry is None:
            return
        from vco_lib.deferral_emit import emit

        folder = Path(repo_root)
        emit(folder, entry, log=logger)
        print(
            "[resync-driver] stale-image deferral recorded in "
            f"{folder / '.claude' / 'context' / 'UPDATE_DEFERRED.md'}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001 — surfacing must not crash the child
        logger.warning(
            "resync driver: could not record stale-image deferral: %s", exc
        )


def _record_backend_down_deferral(
    repo_root: Path, project_name: str, resync_cmd: str, backend: str,
) -> None:
    """v0.2.105: persist/refresh the service-down flavour of
    ``codegraph_embed_resync_pending`` when the DRIVER refuses (pre-check)
    or converges a soft-skipped walk (post-walk check) for an unreachable
    embedding backend. Same discipline as
    :func:`_record_stale_image_deferral` (the stale-image flavour): the owed
    work must stay owed, so the deferral retry driver re-runs the resync once
    the backend answers. The DRIVER-TIME builder
    (:func:`build_backend_down_deferral`) carries text honest about WHEN the
    backend was down — never the update-time wording. Soft-fail throughout."""
    try:
        entry = build_backend_down_deferral(project_name, resync_cmd, backend=backend)
        if entry is None:
            return
        from vco_lib.deferral_emit import emit

        folder = Path(repo_root)
        emit(folder, entry, log=logger)
        print(
            "[resync-driver] backend-down deferral recorded in "
            f"{folder / '.claude' / 'context' / 'UPDATE_DEFERRED.md'}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001 — surfacing must not crash the child
        logger.warning(
            "resync driver: could not record backend-down deferral: %s", exc
        )


def build_unconverged_deferral(
    project_name: str,
    counts: Optional[dict],
    command_to_apply: str,
    stuck_identities: "Optional[list]" = None,
    *,
    orphan_interactions: Optional[int] = None,
) -> Optional["_DeferralEntryT"]:
    """R-7 (v0.2.73): the ONE-TIME "resync did not converge" ledger entry.

    Written by the post-walk verifier when stale rows remain (or convergence
    could not be verified). Per the deferred-over-autoconverge design ruling
    this is a one-time surface, NOT a per-update reconciler loop: install.py
    treats the condition id as FOREIGN (preserved verbatim, A-2) and resolves
    it ONLY on a positive zero-stale probe (R-6). Fields are single-line —
    the Markdown round-trip truncates multi-line field values (A-3).

    v0.2.91 (WP-C): ``stuck_identities`` (from :func:`list_owed_row_identities`)
    is appended to ``detected`` when the walk made NO progress — the entry then
    names the exact rows that did not converge instead of only counting them.

    v0.2.103 (R12-F4/F5): ``orphan_interactions`` (a POSITIVE count) selects
    the ORPHAN flavour — its own condition id (:data:`_ORPHAN_CONDITION_ID`,
    classed ``action_required`` because only a manual consented cleanup
    clears it) and prose that is TRUE for it: the command deletes ONLY the
    provably dead orphan rows it names, never a row a walk could still own.
    ONE builder, parameterised — no second deferral builder.

    v0.2.105 (prune lane): the command is the TARGETED orphan cleanup
    (:func:`orphan_cleanup_command` → :func:`vco_lib.codegraph_source_purge.prune_orphan_interactions`).
    The pre-v0.2.105 remedy (``--run-resync --prune-stale``) re-walked the
    repository root and pruned every unvisited row — which deleted every
    ENABLED extra code folder's rows with the orphans; the printed command
    must never do that again.
    """
    if DeferralEntry is None:
        return None
    if orphan_interactions:
        return DeferralEntry(
            condition_id=_ORPHAN_CONDITION_ID,
            title="Code-graph orphan rows pending a consented cleanup",
            detected=(
                f"A background code-graph resync for project '{project_name}' "
                f"converged every stale row, but {orphan_interactions} "
                "CodeInteraction row(s) written before file anchors existed "
                "remain: no file_path, and no source reference at all (or "
                "only dangling ones) — provably dead rows no walk re-embeds."
            ),
            why_deferred=(
                "Removing them is a user-consented action, never automatic. "
                "The command below is a TARGETED cleanup: it deletes exactly "
                "these provably-dead rows (no file_path, and no reference at "
                "all or only dangling ones — verified per row before "
                "deletion) and NOTHING else: no code-graph walk runs, no "
                "file-anchored row is touched, and rows of extra code "
                "folders are never judged. Anything uncertain is kept, and a "
                "row is deleted only after the whole scan completed. On a "
                "clean pass the command clears this entry itself; if any "
                "deletion fails, the entry stays and lists the failure."
            ),
            command_to_apply=command_to_apply,
            severity="warning",
            kg_node_refs=[],
        )
    if counts is not None:
        owed = ", ".join(f"{k}: {v}" for k, v in counts.items() if v) or "unknown"
        detected = (
            f"A background code-graph resync for project '{project_name}' "
            f"finished but stale rows remain ({owed}). Retrieval still works "
            "via the previously stored vectors; the stale rows are just not "
            "re-embedded under the current revision yet."
        )
    else:
        detected = (
            f"A background code-graph resync for project '{project_name}' "
            "finished but convergence could not be verified (the stale-row "
            "probe was unavailable)."
        )
    if stuck_identities:
        # Single line (A-3: the Markdown round-trip truncates multi-line field
        # values), bounded — the identities are a diagnosis aid, not a dump.
        rendered = "; ".join(
            f"{i.get('collection', '?')} {i.get('uuid', '?')} "
            f"{i.get('full_name') or i.get('path') or '?'}"
            f" ({i.get('path') or '?'})"
            for i in stuck_identities[:12]
        )
        detected += (
            " The walk made NO progress since the previous run (identical owed "
            f"count), so the following rows are stuck: {rendered}."
        )
    return DeferralEntry(
        condition_id=_CONDITION_ID,
        title="Code-graph resync did not fully converge",
        detected=detected,
        why_deferred=(
            "Background resyncs are best-effort and never force-applied. "
            "Re-running the command below re-embeds only the remaining stale "
            "rows (cheap, resumable). The entry clears automatically once a "
            "later update's probe confirms zero owed rows; since v0.2.91 the "
            "walk also deletes rows for entities that were refactored out of a "
            "file it re-walked, so a repo that only drifted by ordinary "
            "refactoring converges on the next walk without any manual step."
        ),
        command_to_apply=command_to_apply,
        severity="warning",
        kg_node_refs=[],
    )


def _resolve_persisted_resync_deferral(repo_root: Path) -> None:
    """Remove a persisted resync ledger entry (converged). Read-merge-write
    like every non-install.py deferral writer; soft-fail with a log line.

    v0.2.83 (WP-B1): routed through the ONE emitter home
    (vco_lib.deferral_emit) — locked read-modify-write, foreign entries
    preserved. ``resolve_conditions`` returns how many of the given IDs were
    present (and dropped), so the "resolved" log line still fires only when the
    entry actually existed."""
    try:
        from vco_lib.deferral_emit import resolve_conditions

        folder = Path(repo_root)
        removed = resolve_conditions(folder, (_CONDITION_ID,), log=logger)
        if removed:
            logger.info("resync driver: resolved persisted resync deferral")
    except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
        logger.warning("resync driver: could not resolve deferral: %s", exc)


def _record_unconverged_deferral(
    repo_root: Path,
    project_name: str,
    counts: Optional[dict],
    resume_cmd: str,
    stuck_identities: "Optional[list]" = None,
) -> None:
    """Persist the one-time unconverged entry. Read-merge-write; soft-fail.

    v0.2.83 (WP-B1): routed through the ONE emitter home
    (vco_lib.deferral_emit) — locked read-modify-write, foreign entries
    preserved."""
    try:
        entry = build_unconverged_deferral(
            project_name, counts, resume_cmd, stuck_identities,
        )
        if entry is None:
            return
        from vco_lib.deferral_emit import emit

        folder = Path(repo_root)
        emit(folder, entry, log=logger)
        print(
            "[resync-driver] one-time deferral recorded in "
            f"{folder / '.claude' / 'context' / 'UPDATE_DEFERRED.md'}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001 — surfacing must not crash the child
        logger.warning("resync driver: could not record deferral: %s", exc)


def _record_orphan_interactions_deferral(
    repo_root: Path, project_name: str, count: int, command_to_apply: str,
) -> None:
    """R12-F4/F5: persist the provable-orphan entry (own condition id,
    action_required). Read-merge-write through the ONE emitter home, same
    discipline as :func:`_record_unconverged_deferral`; soft-fail."""
    try:
        entry = build_unconverged_deferral(
            project_name, None, command_to_apply, orphan_interactions=int(count),
        )
        if entry is None:
            return
        from vco_lib.deferral_emit import emit

        folder = Path(repo_root)
        emit(folder, entry, log=logger)
        print(
            "[resync-driver] orphan-interaction deferral recorded in "
            f"{folder / '.claude' / 'context' / 'UPDATE_DEFERRED.md'}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001 — surfacing must not crash the child
        logger.warning(
            "resync driver: could not record orphan deferral: %s", exc
        )


def _resolve_orphan_interactions_deferral(repo_root: Path) -> None:
    """R12-F4: the orphan entry's paired clear — a later driver run whose
    orphan probe is POSITIVELY zero resolves it (the consented prune walk
    removed the rows). Read-merge-write; soft-fail."""
    try:
        from vco_lib.deferral_emit import resolve_conditions

        folder = Path(repo_root)
        removed = resolve_conditions(folder, (_ORPHAN_CONDITION_ID,), log=logger)
        if removed:
            logger.info(
                "resync driver: resolved orphan-interaction deferral"
            )
    except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
        logger.warning(
            "resync driver: could not resolve orphan deferral: %s", exc
        )


def clear_orphan_interactions_deferral_if_zero(
    project_name: str,
    *,
    repo_root: Optional[Path],
    client=None,
    weaviate_url: Optional[str] = None,
    grpc_port: Optional[int] = None,
) -> Optional[bool]:
    """R14-B1: the analyzer-side clear — after a reaping-enabled full
    ``--prune-stale`` walk, re-count the orphans through the SAME probe
    (:func:`count_orphan_interaction_rows`) and resolve the
    ``codegraph_orphan_interactions_pending`` entry on a POSITIVE zero (the
    walk reaped them, or there were none).

    Returns ``True`` when the entry was resolved, ``False`` when orphans
    remain, ``None`` when the count was undeterminable (never a clear).
    Never raises; a ledger write failure logs and returns the count's
    verdict unchanged.
    """
    count = count_orphan_interaction_rows(
        project_name, repo_root=repo_root, client=client,
        weaviate_url=weaviate_url, grpc_port=grpc_port,
    )
    if count is None or count > 0 or repo_root is None:
        return False if count is not None else None
    try:
        from vco_lib.deferral_emit import resolve_conditions

        removed = resolve_conditions(
            Path(repo_root), (_ORPHAN_CONDITION_ID,), log=logger,
        ) if repo_root is not None else 0
        if removed:
            logger.info(
                "codegraph orphan cleanup: resolved the orphan-interaction "
                "deferral (probe count is zero after the prune walk)"
            )
        return True
    except Exception as exc:  # noqa: BLE001 — ledger write is best-effort
        logger.warning(
            "codegraph orphan cleanup: could not resolve deferral: %s", exc
        )
        return True


def clear_orphan_deferral_after_reaping(analyzer: Any) -> None:
    """v0.2.105 (prune lane, extracted from the analyzer's R14-B1 tail):
    after a reaping-enabled full ``--prune-stale`` walk, re-count the
    orphans through the SAME probe and clear the pending-orphan deferral on
    a positive zero (:func:`clear_orphan_interactions_deferral_if_zero`).

    ``analyzer`` is the :class:`~analyze_code_graph.CodeGraphAnalyzer`
    (duck-typed, like ``codegraph_schema.ensure_analyzer_properties``):
    reads ``project_name``, ``_analyze_repo_root_raw`` (R16-B-N1: the RAW
    root form decides — rows are STAMPED with it; the resolved root's
    primary set misses raw-stamped rows on a symlinked repo),
    ``_analyze_repo_root`` (fallback) and ``client``. Never raises: a
    failed clear check must not wedge the prune pass.
    """
    raw_root = str(getattr(analyzer, "_analyze_repo_root_raw", "") or "")
    try:
        clear_orphan_interactions_deferral_if_zero(
            str(getattr(analyzer, "project_name", "") or ""),
            repo_root=(Path(raw_root) if raw_root
                       else getattr(analyzer, "_analyze_repo_root", None)),
            client=getattr(analyzer, "client", None),
        )
    except Exception as exc:  # noqa: BLE001 — never wedge the prune
        print(f"⚠️  orphan-deferral clear check failed: {exc}", file=sys.stderr)


# ─── Stale-env hub-token fallback (v0.2.91, WP-D item 4) ───────────────
#
# MUST MATCH the SSOT `vco_lib/project_config.py::_stale_env_token_fallback`
# and the mirrors in `vco_lib/access_resolver.py`,
# `claude_mcp_servers/weaviate_mcp/server.py`,
# (the removed `vco_lib/cli/verify_diagrams.py` and
# `claude_mcp_servers/wrappers/_base.py` carried copies until v0.2.102),
# `templates/scripts/vct_access_check.{sh,ps1}`,
# `vct_secrets_resolve.{sh,ps1}`, `vct_project_config.{sh,ps1}`,
# `launcher/tools/vct-cli/src/main.rs` and `tools/vct-secrets/vct`.
# Locked by tests/test_stale_env_token_parity_v0291.py.
#
# NO LATCH here (deliberate, verified): the shared wire helper
# `_hub_post_codegraph_build` has exactly two one-shot callers, each in its
# own short-lived process — `_register_spawn_with_hub` fires ONCE per driver
# run (at its start) and `_report_terminal_to_hub` fires ONCE per walk
# completion (both in the detached driver process) — unlike the MCP surfaces,
# there is no long-lived process that would re-present the dead pin.

#: The ONE definitive line. Byte-identical to every mirror.
STALE_ENV_TOKEN_MESSAGE = (
    "stale VCT_HUB_TOKEN in env overridden by on-disk hub.token — "
    "run `unset VCT_HUB_TOKEN` or open a new shell"
)


def _stale_env_token_fallback(root: Path) -> Optional[str]:
    """The on-disk token to retry with, or ``None`` to leave alone.

    Rules, in order (identical in every mirror): strict pin set → None;
    no env token → None; no readable on-disk token → None; on-disk equals
    env → None. ``root`` is the already-resolved ``vct_root_dir()`` so
    this helper does no path work of its own.
    """
    if os.environ.get("VCT_HUB_TOKEN_STRICT", "").strip() == "1":
        return None
    env_tok = (os.environ.get("VCT_HUB_TOKEN") or "").strip()
    if not env_tok:
        return None
    try:
        disk_tok = (root / "hub.token").read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 — best-effort, never a gate
        return None
    if not disk_tok or disk_tok == env_tok:
        return None
    return disk_tok


def _hub_post_codegraph_build(project_name: str, payload: dict,
                              path_suffix: str = ""):
    """The ONE wire helper for BOTH halves of the R-4 detached-walk build
    contract — registration (``_register_spawn_with_hub``) and terminal
    report (``_report_terminal_to_hub``). Registration and completion are
    one contract (see the KG rule "pid-liveness tracking needs a terminal
    report"): both halves resolve port/token/URL HERE so they can never
    drift apart.

    Wire contract (Rust half: ``modules_api.rs``):

        POST http://127.0.0.1:<port>/api/v1/projects/<project>/codegraph-builds
             — registration (``path_suffix=""``,
               ``register_codegraph_build``)
        POST .../projects/<project>/codegraph-builds/terminal
             — terminal report (``path_suffix="/terminal"``,
               ``report_codegraph_build_terminal``)
        POST .../projects/<project>/codegraph-builds/progress
             — files n / N while the walk runs (``path_suffix="/progress"``,
               ``report_codegraph_build_progress``; sent by
               ``_walk_progress_channel``). A subpath for the same reason:
               a hub older than the route answers 404, never a registration.

    The terminal report is a SUBPATH, not a status on the registration
    route (M4, v0.2.91): a pre-#31 hub ignores unknown body fields, so a
    terminal payload on the base route would have EXECUTED as a
    registration there — able to clobber a superseding walk's fresh running
    row with the dead reporter's pid. On the subpath an old hub simply
    404s, which lands in the callers' soft-skip: the exact pre-fix degrade
    (row untouched).

    Raises on ANY failure (hub down, 404 on older hubs, token missing/
    refused) — the two public wrappers own the soft-fail posture and log
    at debug. Returns the HTTP response object on success.
    """
    import json as _json
    import urllib.error
    import urllib.parse
    import urllib.request

    from vco_lib.paths import vct_root_dir

    root = vct_root_dir()
    # The ONE Python hub-port reader (v0.2.97), imported locally like every
    # other vco_lib import in this function.
    from vco_lib.hub_ensure import resolve_hub_port

    port = resolve_hub_port(root)
    token = os.environ.get("VCT_HUB_TOKEN") or ""
    if not token:
        token = (root / "hub.token").read_text(encoding="utf-8").strip()
    body = _json.dumps(payload).encode("utf-8")
    url = (
        f"http://127.0.0.1:{port}/api/v1/projects/"
        f"{urllib.parse.quote(project_name, safe='')}/codegraph-builds"
        f"{path_suffix}"
    )

    def _post(bearer: str):
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {bearer}",
                "Content-Type": "application/json",
            },
        )
        return open_url(req, timeout=3.0)

    try:
        return _post(token)
    except urllib.error.HTTPError as http_exc:
        # v0.2.91 (WP-D item 4) — STALE-ENV FALLBACK. `$VCT_HUB_TOKEN`
        # wins above and the hub rotates `hub.token` on every start,
        # so an install run launched from a pre-update shell presented
        # a dead credential: the build row never registered, and the
        # GUI showed no running walk. On a PROVABLE refusal (401/403)
        # with a provably-stale pin, retry ONCE with the on-disk
        # token. NO latch here — each caller runs once per spawn/walk
        # in its own short-lived process.
        # MUST MATCH the SSOT
        # `vco_lib/project_config.py::_stale_env_token_fallback`.
        # A failed retry re-raises the ORIGINAL error into the callers'
        # soft no-op debug line — this wire is observability, never a
        # gate on the spawn or the walk.
        if http_exc.code not in (401, 403):
            raise
        fallback = _stale_env_token_fallback(root)
        if fallback is None:
            raise
        try:
            resp = _post(fallback)
        except Exception:
            raise http_exc from None
        logger.warning("%s", STALE_ENV_TOKEN_MESSAGE)
        return resp


class _walk_progress_channel:
    """Context manager around the driver's analyzer run: the walk's live
    progress (files n / N) reaches the hub while it runs, not only "started"
    and "finished". The mechanism lives in ``vco_lib.codegraph_walk_progress``
    (kept out of this file); this is the driver's thin end of it:

    * names the progress file to the analyzer child through the environment
      (inherited — the ``subprocess.run`` call itself is unchanged, and an
      analyzer copy older than the channel simply ignores the variable);
    * relays that file to ``POST …/codegraph-builds/progress`` on the wire
      helper registration and the terminal report already use.

    Observability only: nothing in here can fail, delay or change the walk.
    """

    def __init__(self, project_name: str, repo_root: "Path | str") -> None:
        self._project_name = project_name
        self._repo_root = repo_root
        self._relay = None
        self._env_key: Optional[str] = None
        self._env_prev: Optional[str] = None

    def __enter__(self) -> "_walk_progress_channel":
        try:
            from vco_lib import codegraph_walk_progress as _wp

            path = _wp.progress_path(self._repo_root)
            relay = _wp.HubRelay(
                path,
                post=lambda body: _hub_post_codegraph_build(
                    self._project_name, body, path_suffix="/progress"),
                pid=os.getpid(), repo_root=self._repo_root,
            )
            relay.__enter__()
            self._relay = relay
            self._env_key = _wp.PROGRESS_FILE_ENV
            self._env_prev = os.environ.get(self._env_key)
            os.environ[self._env_key] = str(path)
        except Exception as exc:  # noqa: BLE001 — never a gate on the walk
            logger.debug("codegraph resync: walk-progress channel not started: %s", exc)
        return self

    def __exit__(self, *_exc: object) -> None:
        try:
            if self._env_key is not None:
                if self._env_prev is None:
                    os.environ.pop(self._env_key, None)
                else:
                    os.environ[self._env_key] = self._env_prev
            if self._relay is not None:
                self._relay.__exit__(None, None, None)
        except Exception as exc:  # noqa: BLE001 — never a gate on the walk
            logger.debug("codegraph resync: walk-progress channel not closed: %s", exc)


def _register_spawn_with_hub(
    project_name: str, pid: int, repo_root: "Path | str | None" = None
) -> None:
    """R-4 (Python half, registration): best-effort registration of the
    detached resync driver in the launcher's ``code_graph_builds`` tracker
    via vct-hub, so the GUI top progress shows the walk and the boot
    orphan-sweep can death-detect it (pid-aliveness).

    Called by the DRIVER with its own ``os.getpid()``
    (:func:`run_resync_and_verify`), never by the spawner: the hub matches
    the walk's progress and terminal reports by exact pid, and the spawner's
    ``Popen().pid`` is not the driver's on Windows, where a venv's
    ``Scripts\\python.exe`` is a redirector that runs the real interpreter as
    its child. The name is historical.

    Body: ``{"status": "running", "pid": <pid>, "source": "install_resync",
    "repo_root": "<abs repo root>"}`` — see ``_hub_post_codegraph_build``
    for the shared wire contract. The COMPLETION half of this contract is
    ``_report_terminal_to_hub`` (v0.2.91 #31): without it, every successful
    walk was later mislabeled "failed" by the pid-aliveness reconciler,
    because a success-exit and a mid-run death are indistinguishable from
    pid-gone alone.

    ``repo_root`` is the PRIMARY resolver on the hub side: ``project_name`` is
    the codegraph project name (Weaviate class prefix), which is neither the
    launcher project id nor its slug, so the ``<project>`` path segment can't
    be resolved from id/slug alone. The hub matches ``repo_root`` against the
    launcher's indexed ``folder_path`` (canonical match), falling back to
    id/slug. (Pre-gate correctness audit C-3.)

    Hub down / endpoint absent (404 on older hubs) / token missing → soft
    no-op logged at debug. Registration is observability, never a gate on the
    spawn.
    """
    try:
        # repo_root is the PRIMARY resolver on the hub side: project_name here
        # is the codegraph project name (Weaviate class prefix), which is
        # neither the launcher project id nor its slug — the hub can't resolve
        # it from the path segment alone. The repo root path IS indexed by the
        # launcher, so we send it in the body for a reliable match. (C-3.)
        _payload = {"status": "running", "pid": int(pid), "source": "install_resync"}
        if repo_root:
            _payload["repo_root"] = str(repo_root)
        resp = _hub_post_codegraph_build(project_name, _payload)
        logger.info(
            "codegraph resync: registered spawn with hub (HTTP %s)",
            getattr(resp, "status", "?"),
        )
    except Exception as exc:  # noqa: BLE001 — observability, never a gate
        logger.debug("codegraph resync: hub registration skipped: %s", exc)


# ─── Terminal report (v0.2.91 #31 — the completion half of R-4) ─────────
#
# Field failure 2026-08-28: a hub-registered walk SUCCEEDED (analyzer exit 0,
# 0 insert errors), the driver exited, and ~24 min later the launcher's
# pid-aliveness reconciler classified the dead pid as "the walk died before
# completing" — a false failure on a healthy code graph, with files_analyzed=0
# and log_tail NULL as the fingerprint. Rule (KG: pid-liveness-tracking-needs-
# a-terminal-report-2026-08-28): never ship the register half without the
# terminal half. The driver now posts success/partial/failed/skipped +
# stats through the SAME wire it registered on; the reconciler keeps firing,
# but only for rows with no terminal status — which is now genuinely "died or
# lost". (`skipped` is v0.2.106: the run a twin walk made unnecessary.)

#: Byte cap for the log tail carried on the terminal report. Mirrors the
#: launcher DB layer's LOG_TAIL_MAX_BYTES (db/log_tail.rs) — the hub caps
#: again defensively on write.
_TERMINAL_LOG_TAIL_MAX_BYTES = 4096

#: Scan window over the END of the shared resync log for the analyzer's
#: machine-readable summary lines ("Files analyzed:", "PRUNE_FAILURES=",
#: "CODEGRAPH_PROVENANCE") — all printed at the end of a walk.
_TERMINAL_LOG_SCAN_MAX_BYTES = 256 * 1024

#: Byte cap for the error message carried on the terminal report.
_TERMINAL_ERROR_MAX_CHARS = 512


def _terminal_status_for(rc: int, prune_failures: "int | None") -> str:
    """Terminal build status for the detached walk's analyzer outcome.

    PARITY with the launcher-spawned reader (``commands/codegraph.rs``:
    non-zero exit → ``failed``; exit 0 with ``PRUNE_FAILURES=N``, N>0 →
    ``partial`` via ``success_or_partial_status``; otherwise ``success``).
    Deliberately keyed on the ANALYZER outcome, not the driver's post-walk
    convergence probe — convergence is the resync LEDGER's domain
    (``codegraph_embed_resync_pending``), while the build row mirrors what
    the launcher-spawned path would have recorded for the same run.
    """
    if rc != 0:
        return "failed"
    if (prune_failures or 0) > 0:
        return "partial"
    return "success"


def _parse_analyzer_stats(text: str) -> dict:
    """Parse the analyzer's machine-readable summary lines out of a resync
    log window. Returns ``{"files_analyzed": int|None, "prune_failures":
    int|None, "analyzed_commit": str|None}`` — ``None`` = line absent or
    unparseable (absent stats are honest; never fabricated).

    Python twin of the launcher's stdout readers — must match the emit
    sites AND the Rust parsers:
      * ``templates/scripts/analyze_code_graph.py`` — "Files analyzed: N"
        and ``PRUNE_FAILURES=N`` (strict ``^PRUNE_FAILURES=\\d+$`` shape);
      * ``vco_lib/codegraph_guards.py::provenance_line`` —
        ``CODEGRAPH_PROVENANCE ... analyzed_commit=<sha|none>``;
      * ``launcher/src-tauri/src/commands/codegraph.rs`` —
        ``parse_files_analyzed`` / ``parse_prune_failures`` /
        ``parse_codegraph_provenance``.
    Last occurrence wins for every key (the freshest line is authoritative
    — matches the Rust provenance parser's bottom-up scan; the summary
    lines appear once per run in practice).
    """
    stats: dict = {
        "files_analyzed": None,
        "prune_failures": None,
        "analyzed_commit": None,
    }
    for line in text.splitlines():
        trimmed = line.strip()
        idx = trimmed.find("Files analyzed:")
        if idx != -1:
            tokens = trimmed[idx + len("Files analyzed:"):].split()
            if tokens:
                try:
                    stats["files_analyzed"] = int(tokens[0])
                except ValueError:
                    pass
            continue
        if trimmed.startswith("PRUNE_FAILURES="):
            digits = trimmed[len("PRUNE_FAILURES="):]
            if digits.isdigit():
                stats["prune_failures"] = int(digits)
            continue
        if trimmed.startswith("CODEGRAPH_PROVENANCE "):
            for tok in trimmed.split()[1:]:
                if tok.startswith("analyzed_commit="):
                    commit = tok[len("analyzed_commit="):]
                    stats["analyzed_commit"] = None if commit == "none" else commit
    return stats


def _read_spawn_log_window(log_path: "Path | str | None") -> Optional[str]:
    """The bounded tail window of the shared per-spawn resync log.

    This module's call shape of the ONE reader
    (:func:`vco_lib.codegraph_analyzer_outcome.read_log_window`): the analyzer
    inherited the log's fd and has EXITED by the time this runs, so its
    end-of-walk lines are flushed and on disk. ``None`` when it could not be
    read (no path — e.g. the spawn degraded to DEVNULL — missing file, read
    error). Soft-fail by contract.
    """
    return _read_log_window(log_path, _TERMINAL_LOG_SCAN_MAX_BYTES)


def _collect_terminal_stats(
    log_path: "Path | str | None",
) -> "tuple[dict, Optional[str]]":
    """Read the tail window of the shared per-spawn resync log and extract
    (stats dict, bounded log tail). The analyzer inherited the driver's
    stdout fd (the log file) and has EXITED by the time this runs, so its
    end-of-walk summary lines are flushed and on disk. Soft-fail: any read
    problem (no path passed — e.g. the spawn degraded to DEVNULL — missing
    file, decode issue) → (all-None stats, no tail); the terminal report
    still goes out with the status alone.
    """
    empty = {"files_analyzed": None, "prune_failures": None, "analyzed_commit": None}
    window = _read_spawn_log_window(log_path)
    if window is None:
        return empty, None
    tail = (
        window.encode("utf-8")[-_TERMINAL_LOG_TAIL_MAX_BYTES:]
        .decode("utf-8", errors="replace")
    )
    return _parse_analyzer_stats(window), tail


def _report_terminal_to_hub(
    project_name: str,
    status: str,
    *,
    repo_root: "Path | str | None" = None,
    files_analyzed: "int | None" = None,
    duration_ms: "int | None" = None,
    error_message: "str | None" = None,
    log_tail: "str | None" = None,
    analyzed_commit: "str | None" = None,
) -> None:
    """R-4 (Python half, TERMINAL report — v0.2.91 #31): post the walk's
    outcome through the same wire the spawn registered on, so the
    ``code_graph_builds`` row finalizes instead of being false-failed by the
    pid-aliveness reconciler after the driver exits.

    Posts to the ``/terminal`` SUBPATH of the registration route (M4 — see
    ``_hub_post_codegraph_build``: on a pre-#31 hub the subpath 404s into
    this function's soft-skip, the exact pre-fix degrade; the base route
    would instead have executed the report as a registration there). Body
    extends the registration payload: ``{"status": "success"|"partial"|
    "failed"|"skipped", "pid": <driver pid>, "source": "install_resync",
    "repo_root":
    ..., "files_analyzed": N?, "duration_ms": M?, "error_message": ...?,
    "log_tail": ...?, "analyzed_commit": ...?}``. ``pid`` is this driver
    process, ``os.getpid()`` — the pid the driver registered itself with in
    :func:`run_resync_and_verify` (never the spawner's ``Popen().pid``, which
    on Windows is the venv redirector's); the hub finalizes ONLY a
    still-``running`` row carrying this exact pid, so a superseding walk's
    fresh registration is never clobbered by a stale report.

    Same soft-fail posture as registration: hub down / endpoint absent /
    token missing → debug log, never a gate on the driver's exit.
    """
    try:
        payload: dict = {
            "status": status,
            "pid": os.getpid(),
            "source": "install_resync",
        }
        if repo_root:
            payload["repo_root"] = str(repo_root)
        if files_analyzed is not None:
            payload["files_analyzed"] = int(files_analyzed)
        if duration_ms is not None:
            payload["duration_ms"] = int(duration_ms)
        if error_message:
            payload["error_message"] = str(error_message)[:_TERMINAL_ERROR_MAX_CHARS]
        if log_tail:
            payload["log_tail"] = log_tail
        if analyzed_commit:
            payload["analyzed_commit"] = analyzed_commit
        try:
            resp = _hub_post_codegraph_build(project_name, payload,
                                             path_suffix="/terminal")
        except Exception as exc:
            # Version skew (v0.2.106 fix round 1, U1-5): a hub older than
            # v0.2.106 refuses "skipped" with 400 invalid_status, which left
            # the row running for the pid sweep to call "the walk died before
            # completing" — worse than the old explicit report. Retry ONCE as
            # "failed" with the same reason (the pre-v0.2.106 behaviour): the
            # row then says what happened, in words.
            if status != "skipped" or not _is_invalid_status_refusal(exc):
                raise
            payload["status"] = "failed"
            resp = _hub_post_codegraph_build(project_name, payload,
                                             path_suffix="/terminal")
            status = "failed (this hub predates 'skipped')"
        logger.info(
            "codegraph resync: reported terminal '%s' to hub (HTTP %s)",
            status,
            getattr(resp, "status", "?"),
        )
    except Exception as exc:  # noqa: BLE001 — observability, never a gate
        logger.debug("codegraph resync: hub terminal report skipped: %s", exc)


def _is_invalid_status_refusal(exc: BaseException) -> bool:
    """A 400 whose JSON body names ``invalid_status`` — an older hub refusing
    a terminal status it does not know yet. Never raises."""
    import urllib.error

    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 400:
        return False
    try:
        return b"invalid_status" in (exc.read() or b"")
    except Exception:  # noqa: BLE001
        return False


def _report_skip_to_hub(project_name: str, repo_root: "Path | str | None",
                        reason: str) -> None:
    """The ONE home of a driver's "this run was skipped" terminal report
    (the walk-claim skip and the revision heal that re-extracts nothing).
    A no-op on the hub whenever this driver's pid does not own a running
    row. Soft-fail."""
    try:
        _report_terminal_to_hub(
            project_name, "skipped", repo_root=repo_root,
            files_analyzed=0, duration_ms=0, error_message=reason,
        )
    except Exception as exc:  # noqa: BLE001 — observability, never a gate
        logger.debug("resync driver: skip report raised: %s", exc)


def _maybe_run_exposure_heal(repo_root: Path, project_name: str) -> bool:
    """v0.2.96 (M-2): run this project's owed one-time truncation-exposure
    heal, if owed.

    Returns True iff this project's demote is positively ACCOUNTED FOR — it
    either succeeded with zero failed rows in THIS pass, or a previous pass
    recorded it (``demoted[project]``) and this pass therefore performs none.
    That is the driver's gate for discharging the project's owed entry
    (``healed[project]``) on convergence: clearing over un-demoted rows would
    silently under-heal, because they hash-skip the walk and stay truncated.
    False in every other shape: no bump owed for THIS project, image verdict
    not POSITIVELY current, demote undeterminable, or partial demote failure
    — in all of them the project's owed entry SURVIVES for the next resync,
    and other projects' owed state is never consulted or touched here.

    The DEMOTE is one-time per project and the DISCHARGE is not: convergence
    may arrive several passes later (or never). Both gates therefore stay in
    force on every pass — including the freshness one, so a later walk under
    an unproven image cannot declare the project healed.

    A project that owes nothing asks ONCE whether anybody ever detected it
    (``code_embed_exposure.detect_from_history``): update-time detection runs
    for a single project and a root without current-revision rows recorded
    nothing for anyone.

    Freshness is judged against the INSTALL root (the tree that carries the
    service source) whenever ``repo_root`` is a sourceless user project —
    that resolution lives inside :func:`code_embed_image_verdict` since the
    v0.2.96 ship-gate MAJOR-2 fix (before it, the heal made the install-root
    probe itself and the WP-3 gate did not, so the heal was STRICTER than the
    gate that is supposed to protect it). ``unknown`` must keep the marker
    owed rather than re-embed through a service whose freshness could not be
    proven: the WP-3 gate lets ``unknown`` proceed for ordinary walks, and
    the heal is stricter because the ordinary walk re-embeds nothing while
    the heal re-embeds everything.
    """
    from vco_lib import code_embed_exposure as _exposure

    if not _exposure.exposure_bump_owed(project_name):
        # v0.2.96 (owner ruling 2026-09-22): the heal may be owed and simply
        # never DETECTED. Update-time detection runs for ONE project — the
        # one whose maintenance step is running — and keys completion on THAT
        # project's rows, so a root with no current-revision rows records
        # nothing and every project on the machine is left unowed. The
        # project's own resync therefore asks for itself, from the surviving
        # machine-level history only (the live arm would say "current" — that
        # is this function's own precondition). Cheapest disqualifier first:
        # a machine that never saw a truncating image pays one file check.
        status = _exposure.detect_from_history(repo_root, project_name)
        if status == _exposure.STATUS_QUEUED:
            print(
                "[resync-driver] exposure heal: this project's own resync "
                "detected the machine's truncating-image history — the "
                "one-time re-embed is owed here",
                flush=True,
            )
        if not _exposure.exposure_bump_owed(project_name):
            return False
    verdict = code_embed_image_verdict(repo_root)
    if verdict != _CURRENT_VERDICT:
        print(
            "[resync-driver] exposure heal owed but the code-embed image "
            f"verdict is '{verdict}' (a positive 'current' is required) — "
            "marker kept, no re-embed through an unproven service",
            flush=True,
        )
        return False
    if _exposure.exposure_demote_recorded(project_name):
        # v0.2.96 ship-gate MAJOR-3: the demote is ONE-TIME per project, the
        # discharge is not. A project whose walk leaves stuck rows never
        # converges, so re-deriving the demote from the owed state alone
        # re-demoted the entire current-revision set — a full re-embed — on
        # every subsequent update, forever. The rows demoted earlier are still
        # visibly owed (sentinel revision), so THIS walk re-embeds whatever is
        # left; the residual surfaces through the unconverged deferral.
        print(
            "[resync-driver] exposure heal: rows were already demoted in an "
            "earlier pass — no second demote (the one-time re-embed is per "
            "project); this walk re-embeds whatever is still owed",
            flush=True,
        )
        return True
    result = demote_current_revision_rows(project_name)
    if result is None:
        print(
            "[resync-driver] exposure heal: demote undeterminable — marker "
            "kept (the next resync retries)",
            flush=True,
        )
        return False
    demoted = int(result.get("demoted", 0))
    failed = int(result.get("failed", 0))
    print(
        f"[resync-driver] exposure heal: demoted {demoted} row(s) to "
        f"embed_revision=0 for the one-time re-embed through the fixed "
        f"service (failures: {failed})",
        flush=True,
    )
    if failed:
        # Un-demoted rows would hash-skip the walk and stay truncated, so the
        # work is NOT done: leave the demote unrecorded and let the next
        # resync retry it (already-demoted rows are skipped, so the retry
        # only touches the remainder).
        return False
    _exposure.record_exposure_demote(project_name)
    return True


def _active_code_slot(project_name: Optional[str] = None) -> Optional[str]:
    """The named-vector slot ``project_name``'s code graph embeds into — the
    slot the analyzer writes for that graph (``EmbeddingService.for_project``
    with the graph's prefix resolves it exactly as the analyzer's own service
    does: its recorded model, v0.2.102 W6-B2). ``None`` when it
    cannot be resolved (no backend reachable / import failure): the caller then
    does not audit — never guesses a slot to judge rows against."""
    try:
        from vco_lib.embedding_service import EmbeddingService

        svc = EmbeddingService.for_project(codegraph_prefix=project_name)
        try:
            return svc.code_vector_slot or None
        finally:
            try:
                svc.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 — unresolvable → no audit
        logger.info("codegraph resync: active code slot unresolvable: %s", exc)
        return None


def vectorless_audit_owed(project_name: str, current_revision: int) -> bool:
    """Spawn-gate side of the S4 audit: owed unless it already completed for
    this project at ``current_revision`` (the slot half of the key is checked
    by the driver, which can resolve the active slot; a slot switch at an
    unchanged revision is caught on the next spawn for any reason)."""
    key = _audits.recorded_key(_audits.AUDIT_VECTORLESS, project_name)
    return not (key or "").endswith(f"@{int(current_revision)}")


#: The owed-list name of a pending code-model fill (not an audit: it has no
#: ledger record — it stops being owed when the slot is complete and the
#: record flips).
CODE_MODEL_FILL_OWED = "code_model_fill"


def _one_time_audits_owed(
    project_name: str, analyzer: Optional[Path], index_dot_claude: bool,
) -> list:
    """Names of the W1-C one-time audits still owed for ``project_name``
    (spawn-gate view). Never raises; an error reads as "nothing owed" for that
    audit rather than forcing a spawn on every update."""
    owed: list = []
    try:
        if vectorless_audit_owed(project_name, _resolve_embed_revision(analyzer)):
            owed.append(_audits.AUDIT_VECTORLESS)
    except Exception as exc:  # noqa: BLE001
        logger.debug("codegraph resync: vectorless-audit gate read failed: %s", exc)
    try:
        if _audits.audit_owed(_audits.AUDIT_IGNORED_PATHS, project_name,
                              ignore_set_key(index_dot_claude)):
            owed.append(_audits.AUDIT_IGNORED_PATHS)
    except Exception as exc:  # noqa: BLE001
        logger.debug("codegraph resync: ignore-purge gate read failed: %s", exc)
    # v0.2.102 W6-B2 (owner ruling 2026-10-10): a selected code model whose
    # slot is still being filled is owed work of the same kind — the bundle
    # update spawns the ordinary full, revision-gated walk, whose analyzer adds
    # the slot and embeds only the rows that lack it.
    try:
        from vco_lib.code_embed_model import fill_owed

        if fill_owed(project_name):
            owed.append(CODE_MODEL_FILL_OWED)
    except Exception as exc:  # noqa: BLE001
        logger.debug("codegraph resync: code-model fill gate read failed: %s", exc)
    return owed


def spawn_one_time_audits_if_owed(
    repo_root: Path,
    project_name: str,
    *,
    index_dot_claude: bool,
    python_exe: Optional[str] = None,
    spawn=None,
) -> "Optional[ResyncTriggerResult]":
    """Per-project bundle-update entry for the W1-C one-time audits (round 4).

    The audits run only inside the resync driver, and on update a CONVERGED,
    extractor-current project never reached a driver: the bundle path spawned
    only when an extractor re-index was owed (with ``check_owed=False``). This
    launches the ordinary owed-checked spawn exactly when
    :func:`_one_time_audits_owed` says this project still owes one. That is
    the SAME check the spawn gate itself uses, so the two cannot disagree.
    Inside the spawn, the gate re-derives the decision; a project with real
    stale rows simply spawns for those too.

    Returns ``None`` when nothing is owed (no spawn, no probe, no I/O beyond
    the ledger read), else the spawn's :class:`ResyncTriggerResult`. Never
    raises.
    """
    try:
        owed = _one_time_audits_owed(
            project_name, _resolve_analyzer(Path(repo_root)), index_dot_claude,
        )
        if not owed:
            return None
        return (spawn or spawn_background_resync)(
            Path(repo_root), project_name, python_exe=python_exe,
            check_owed=True, index_dot_claude=index_dot_claude,
        )
    except Exception as exc:  # noqa: BLE001 — an update never fails on this
        logger.warning("codegraph resync: one-time audit spawn raised: %s", exc)
        return ResyncTriggerResult(status="failed", message=f"audit spawn raised: {exc}")


def bundle_update_audit_step(
    folder: Path, project_name: str, *, index_dot_claude: bool, log,
) -> "Optional[ResyncTriggerResult]":
    """The per-project bundle update's audit step (``project_init`` keeps a
    3-line shim — it is a mega-file under a size ratchet). Spawns via
    :func:`spawn_one_time_audits_if_owed`, logs the outcome under phase
    ``4.bundle.codegraph_audits``, and emits the spawn's deferral when the
    code-embed service was down (the ONE locked emitter). Never raises."""
    audit = spawn_one_time_audits_if_owed(
        Path(folder), project_name, index_dot_claude=index_dot_claude,
    )
    if audit is None:
        return None
    try:
        log("4.bundle.codegraph_audits",
            "ok" if audit.status in ("launched", "not_owed") else "warn",
            audit.message, data={"status": audit.status, "project": project_name})
        if audit.status == "deferred" and audit.deferral is not None:
            from vco_lib import deferral_emit as _de

            _de.emit(Path(folder), audit.deferral)  # type: ignore[arg-type]  # object-typed field, always a DeferralEntry when deferred
    except Exception as exc:  # noqa: BLE001 — a log/deferral write never blocks an update
        logger.warning("codegraph resync: audit-step bookkeeping failed: %s", exc)
    return audit


def _maybe_run_vectorless_audit(
    project_name: str, *, analyzer_path: Optional[Path] = None,
    slot_resolver=None, client=None,
) -> Optional[dict]:
    """W1-C S4: the ONE-TIME (per project × active slot × embed revision)
    audit for current-revision rows that hold no vector in the active slot.

    Such rows are invisible to everything else. The census and the per-file
    gate judge revision and hash, not vectors, and Weaviate cannot filter on
    "vector missing". So this audit cursor-scans the three walk-convergeable
    classes, fetching only that slot's vector, through the existing M-2 demote
    (``demote_current_revision_rows(vector_slot=...)``). It demotes exactly
    those rows to revision 0. The census then counts them, the stale-file set
    re-walks their files, and the walk's vector-aware fingerprint re-embeds
    them.

    Recorded in the one-time ledger only after a run with zero failures.
    Resumable: a re-run skips rows already demoted. Returns the demote result
    (``None`` when not run or undeterminable). Never raises.
    """
    revision = _resolve_embed_revision(analyzer_path)
    slot = slot_resolver() if slot_resolver else _active_code_slot(project_name)
    if not slot:
        return None
    key = f"{slot}@{revision}"
    if not _audits.audit_owed(_audits.AUDIT_VECTORLESS, project_name, key):
        return None
    result = demote_current_revision_rows(
        project_name, current_revision=revision, vector_slot=slot, client=client,
    )
    if result is None:
        print("[resync-driver] vectorless audit: undeterminable — retried next resync",
              flush=True)
        return None
    print(
        f"[resync-driver] vectorless audit ({key}): demoted {result['demoted']} "
        f"current-revision row(s) with no vector in the active slot "
        f"(failures: {result['failed']})",
        flush=True,
    )
    if not result["failed"]:
        _audits.record_audit(_audits.AUDIT_VECTORLESS, project_name, key)
    return result


def spawn_code_summary_after_walk(
    project_name: str,
    repo_root: Path,
    analyzer_path: Path,
    *,
    log_path: "Path | str | None" = None,
) -> Optional[int]:
    """Spawn ``generate-code-summary.py`` (beside the analyzer) as a detached
    child, AFTER the analyzer has exited (v0.2.100 WP-13). Returns the pid,
    or ``None`` when the script is absent or the spawn failed (logged).

    Detached for the same reason as the other riders: its LLM budget
    (``--max-per-run``) can take far longer than the driver's own work, and
    nothing waits on it. Output is appended to the spawn's shared log when
    one exists. Best-effort: a failure never changes the driver's result.
    """
    summary_script = Path(analyzer_path).parent / "generate-code-summary.py"
    if not summary_script.is_file():
        return None
    summary_argv = [
        _python_exe.resolve_or_current(), str(summary_script),
        "--project", project_name,
        "--project-root", str(repo_root),
    ]
    out_handle = None
    try:
        from vco_lib.install_companions import detached_child_env
        from vco_lib.windowless_spawn import detached_popen_kwargs

        if log_path is not None:
            try:
                out_handle = open(log_path, "ab")
            except OSError as exc:
                logger.debug("code-summary: log not opened (%s) — DEVNULL", exc)
        child_out = out_handle if out_handle is not None else subprocess.DEVNULL
        popen_kwargs = {
            "cwd": str(repo_root),
            "stdout": child_out,
            "stderr": child_out,
            "stdin": subprocess.DEVNULL,
            "env": detached_child_env(),
            **detached_popen_kwargs(),
        }
        print(f"[resync-driver] code-summary rider: {' '.join(summary_argv)}",
              flush=True)
        proc = subprocess.Popen(summary_argv, **popen_kwargs)  # noqa: S603 — argv is ours
        # Handle kept alive — see _DETACHED_CHILDREN.
        _DETACHED_CHILDREN.append(proc)
        return proc.pid
    except Exception as exc:  # noqa: BLE001 — the rider is best-effort
        logger.warning("code-summary spawn failed: %s", exc)
        return None
    finally:
        if out_handle is not None:
            try:
                out_handle.close()
            except OSError:
                pass


#: Machine-wide cap on concurrently RUNNING resync drivers (v0.2.102 W1-C).
#: Every detached driver walks a whole project and embeds through the one GPU /
#: Weaviate, and nothing bounded them across projects: an "Update all" over N
#: projects owed a re-index, or a deferral-retry wave, ran N walks at once.
#: Drivers beyond the cap QUEUE for a slot and are never dropped. Past the wait
#: period a driver keeps queueing while every slot holder is alive ("still
#: queued", once per period) and takes over a slot only when its recorded
#: holder is PROVABLY dead (v0.2.102 W6-U) — so an "Update all" over N projects
#: never starts the N−2 queued walks at once when the period expires. The slot
#: is released on exit or crash (flock semantics); see
#: ``vco_lib.atomic.machine_slot`` (and its known narrow overlap window).
#: v0.2.107: the pool is the ONE bulk-writer pool the owed-work worker also
#: counts against — same directory (``atomic.bulk_slot_dir``) and same size
#: (``atomic.machine_slot_count``: from the RAM, 1 below 12 GiB, 4 from 64 GiB).
#:   VCO_RESYNC_DRIVER_SLOTS   — slots (overrides the RAM-sized count; minimum 1)
#:   VCO_RESYNC_DRIVER_WAIT_S  — wait period in seconds before a dead holder's
#:                               slot may be taken over (default 21600 = 6 h)
_DRIVER_WAIT_ENV = "VCO_RESYNC_DRIVER_WAIT_S"
_DRIVER_WAIT_DEFAULT_S = 6 * 3600.0


def _driver_claim_lock_path(project_name: str) -> Path:
    """Per-project single-flight claim file (v0.2.102 W1-C R5): keyed by the
    project's canonical code-graph prefix (a sanitized project name when the
    prefix cannot be resolved), under the same VCT state dir the machine slots
    use. flock semantics — the claim dies with the holder process, so a
    crashed driver leaves nothing to clean up.

    v0.2.103: the key derivation re-points at
    ``vco_lib.codegraph_walk.claim_key`` — the ONE home both per-project
    claims (this DRIVER claim and the per-project WALK claim
    ``codegraph_walk.walk_claim_lock_path``) derive from, so the two can
    never drift on what "same project" means. Byte-identical output to the
    inline derivation it replaces.
    """
    from vco_lib.codegraph_walk import claim_key

    from vco_lib.atomic import bulk_slot_dir

    return bulk_slot_dir().parent / "resync-driver-claims" / f"{claim_key(project_name)}.lock"


def run_resync_and_verify(
    project_name: str,
    repo_root: Path,
    analyzer_path: Path,
    *,
    prune_stale: bool = False,
    force_rewalk: bool = False,
    index_dot_claude: bool = True,
    log_path: "Path | str | None" = None,
) -> int:
    """R-7 driver entry: takes one of the machine-wide driver slots (queueing
    for one when all are busy), then runs :func:`_run_resync_and_verify_slotted`.

    v0.2.102 (W1-C R5) per-project single-flight: BEFORE queueing for a machine
    slot the driver takes a non-blocking per-project claim
    (:func:`_driver_claim_lock_path`). A second driver for the SAME project —
    e.g. install.py's root trigger and the root's own bundle-update audit step
    on one update — logs one line and returns 0; the one-time audits' own
    ledger stays unrecorded, so the next update/retry re-spawns them (same
    contract as the exposure heal). Caveat: the deferral-retry driver treats
    exit 0 as resolved, so a skipped run clears the retry entry while the
    audits remain owed — acceptable, the bundle-update audit step re-spawns on
    the next update. Ordering is always project-claim THEN machine slot
    (uniform across drivers, so no deadlock). The claim locks on POSIX
    (``flock``) and Windows (``msvcrt``, v0.2.103); only a platform with
    neither degrades to no exclusion.
    """
    from vco_lib.atomic import (
        BULK_SLOTS_ENV,
        LockTimeout,
        bulk_slot_dir,
        exclusive_file_lock,
        machine_slot,
        machine_slot_count,
    )

    claim = exclusive_file_lock(_driver_claim_lock_path(project_name), timeout_s=0)
    try:
        claim.__enter__()
    except LockTimeout:
        print(
            f"[resync-driver] {project_name}: another resync for {project_name} "
            f"is already running — skipping",
            flush=True,
        )
        # No hub report here: this driver registers itself only AFTER taking
        # the claim (below), so a driver that loses it owns no build row —
        # the twin holding the claim keeps its row and reports its outcome.
        # (Before the driver registered itself, the SPAWN registered it and
        # this arm closed that row as "skipped".)
        return 0
    try:
        # R-4 registration, by the driver itself: registration, the progress
        # relay (`_walk_progress_channel`) and the terminal report
        # (`_report_terminal_to_hub`) all carry this process's os.getpid(),
        # the one pid the hub's exact-pid guard can match. Before the
        # queueing below, so a walk waiting for a machine slot already shows
        # as running. Soft: a refused registration (a live twin's row) or a
        # hub that is down never gates the walk.
        _register_spawn_with_hub(project_name, os.getpid(), repo_root=repo_root)

        slots = machine_slot_count()
        wait_s = max(0, env_float(_DRIVER_WAIT_ENV, _DRIVER_WAIT_DEFAULT_S))

        def _on_wait(waited: float) -> None:
            if waited < 1.0:
                msg = (f"all {slots} resync-driver slot(s) are busy — queued "
                       f"({BULK_SLOTS_ENV} raises the cap)")
            else:
                msg = (f"still queued after {waited / 3600:.1f} h — every slot "
                       f"holder is alive, so this driver keeps waiting (never "
                       f"runs over a live holder)")
            print(f"[resync-driver] {project_name}: {msg}", flush=True)

        def _on_takeover(slot_i: int, dead: object) -> None:
            pid = dead.get("pid") if isinstance(dead, dict) else None
            print(f"[resync-driver] {project_name}: slot {slot_i}'s holder "
                  f"(pid {pid}) is gone — taking the slot over", flush=True)

        with machine_slot(bulk_slot_dir(), slots=slots, wait_s=wait_s,
                          on_wait=_on_wait, on_takeover=_on_takeover):
            return _run_resync_and_verify_slotted(
                project_name, repo_root, analyzer_path,
                prune_stale=prune_stale, force_rewalk=force_rewalk,
                index_dot_claude=index_dot_claude, log_path=log_path,
            )
    finally:
        claim.__exit__(None, None, None)


def _run_resync_and_verify_slotted(
    project_name: str,
    repo_root: Path,
    analyzer_path: Path,
    *,
    prune_stale: bool = False,
    force_rewalk: bool = False,
    index_dot_claude: bool = True,
    log_path: "Path | str | None" = None,
) -> int:
    """R-7 driver — runs INSIDE the detached child spawned by
    :func:`spawn_background_resync`.

    0. v0.2.96 (WP-3, review M-1): IMAGE-FRESHNESS GATE. The running
       code-embed image must be provably current before ANY embed runs —
       this function is the ONE point every path converges on (install
       trigger's detached child, the deferral auto-retry handler
       ``retry_codegraph_resync``, and the manual ``--run-resync`` entry
       point), so the gate HERE is the one no caller can bypass. Verdict
       ``stale`` → the analyzer is NOT spawned, the
       ``codegraph_embed_resync_pending`` entry is recorded/refreshed with
       rebuild-first ordering text, a terminal ``failed`` report closes any
       hub row the spawn may have registered, and the driver returns 0.
       ``unknown`` (service not answering, probe could not run, or an image
       that reports a digest nothing on this machine can compare against)
       keeps today's conservative self-degrade: the walk proceeds exactly as
       before this gate existed. A per-project tree is NOT unknown: the
       verdict is judged against the install root that owns the machine's
       one service (ship-gate MAJOR-2), and a pre-v0.2.92 image is caught
       from its ``/health`` alone even when no tree carries the source.
    0a. v0.2.105: BACKEND-REACHABILITY GATE (two arms). The analyzer
       soft-skips with exit 0 when no embedding backend answers, which the
       driver used to relay as terminal ``success``. PRE-check: when the
       backend the walk needs is unreachable (``code_backend_down_waiting``
       — after waiting out a starting container) the analyzer is NOT
       spawned: the ``codegraph_embed_resync_pending`` entry is
       recorded/refreshed (the work stays owed), a terminal ``failed``
       report closes any hub row, and the driver returns 0. POST-walk
       (fix round): a backend that went down between the pre-check and the
       analyzer's own probe is caught by the analyzer's "Code-graph
       analysis skipped" line in this run's shared log and converges on the
       same refusal posture — never a terminal ``success`` for a walk that
       analyzed nothing.
    0b. v0.2.96 (M-2): EXPOSURE HEAL. When the one-time truncation-exposure
       bump is owed for THIS project (``vco_lib.code_embed_exposure`` —
       machine-level ``observed`` evidence and no ``healed`` entry for the
       project yet) and the image verdict against the INSTALL root is
       positively ``current``, every current-revision row is demoted to the
       vectorless sentinel BEFORE the walk, so the walk's existing revision
       gate re-embeds exactly those rows once through the fixed service.
       The project's owed entry discharges (``healed[project]``) only on
       positive convergence with a fully successful demote; every other
       shape keeps it owed (idempotent, resumable).  Other exposed projects
       keep their own owed entries and heal on their own next resync —
       one heal PER exposed project, never one per machine.
    1. Runs the analyzer as a blocking subprocess (NO timeout — project
       rule; the analyzer self-guards per embed request) UNDER the
       per-project walk claim (``vco_lib.codegraph_walk.walk_claim``,
       v0.2.103 — the single-flight every walk spawner takes; a held claim
       skips this run with a log line, never a twin). ``--prune-stale``
       is forwarded only when the spawn confirmed it safe (no extra paths).
       v0.2.107 (revision heal): unless the run is forced (``--force-rewalk``,
       an extractor-generation rung) or pruning, the walk is ONE scoped
       ``--only-files-from <owed files> --revision-heal`` run — the pre-walk
       owed count lists the owed rows' files by cursor and
       :mod:`vco_lib.codegraph_revision_heal` keeps the ones this checkout
       may re-extract (committed, unchanged, present). On any doubt, or with
       nothing eligible, no analyzer runs (nothing changed, nothing deleted,
       a ``skipped`` terminal report) and step 3 keeps the heal owed. Nothing
       owed but deleted-file rows awaiting the sweep, or a code-model slot
       fill owed → the whole-repo walk.
    2. Posts the TERMINAL build status to the hub (v0.2.91 #31 — the
       completion half of the R-4 registration the driver made of itself
       in :func:`run_resync_and_verify`; without it the
       pid-aliveness reconciler false-failed every successful walk).
       ``log_path`` (the spawn's shared per-run log, forwarded via
       ``--log-path``) is where the analyzer's end-of-walk summary lines
       are read back for the report's stats; ``None`` → status-only report.
    3. Re-probes the stale-row counts post-walk.
    4. Positive zero → resolves any persisted resync ledger entry.
       Stale rows remain / probe unavailable → records the ONE-TIME
       unconverged deferral (soft-fail WITH a signal — the RT-5 walk died
       with none).

    Always returns 0: the deferral (not the exit code) carries the signal;
    nothing waits on this process.
    """
    # v0.2.96 (WP-3, register issue 8 / review M-1): THE gate. Placed BEFORE
    # the identity sweep and the owed probes — none of them embed, but all of
    # them are work in service of a walk that must not happen while the image
    # is stale, and the refusal should be the FIRST line in the driver's log.
    # The 2026-09-20 field sequence this closes: update detects a stale image
    # → defers `codegraph_embed_resync_pending` → the deferral's own auto-retry
    # driver runs `--run-resync` → the driver embedded 3 156 requests through
    # the stale image anyway, because the ordering constraint lived only in
    # prose. Every path now passes the same verdict here.
    # v0.2.102 W6-B2: only a walk that embeds THROUGH the container (a
    # CodeSage graph) is refused for a stale image; jina / qwen3 graphs are
    # embedded by Ollama and never touch it.
    if walk_uses_container(project_name) and code_embed_image_verdict(repo_root) == _STALE_VERDICT:
        print(
            "[resync-driver] code-embed image STALE — NOT embedding through "
            "it; rebuild the image first (see UPDATE_DEFERRED.md)",
            flush=True,
        )
        _record_stale_image_deferral(repo_root, project_name, driver_resume_command(
            _python_exe.resolve_or_current(), Path(repo_root), Path(analyzer_path),
            project_name, index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
        ))
        # #31 discipline: this driver's own registration (made in
        # `run_resync_and_verify` on every entry path — update spawn, retry,
        # manual) must not be left to the pid-aliveness reconciler's false
        # "died before completing" verdict. An unregistered pid (the hub
        # refused it for a live twin, or was down) is a soft no-op
        # server-side.
        # Soft-fail as everywhere: observability never gates the exit.
        try:
            _report_terminal_to_hub(
                project_name,
                "failed",
                repo_root=repo_root,
                files_analyzed=0,
                duration_ms=0,
                error_message=(
                    "code-embed image stale — walk refused before any embed "
                    "(rebuild the image first)"
                ),
            )
        except Exception as exc:  # noqa: BLE001 — observability, never a gate
            logger.debug("resync driver: stale-refusal report raised: %s", exc)
        return 0

    # v0.2.105: the backend-reachability gate (PRE-check). The analyzer
    # soft-SKIPS with exit 0 when no embedding backend answers (field
    # 2026-10-23, log resync-VibeCodedOrchestrator-20261023-140259:
    # "Code-graph analysis skipped: active code backend (slot=codesage_embed)
    # is not reachable" followed by "reported terminal 'success' to hub") —
    # and a soft-skipped walk is indistinguishable from a successful one by
    # exit code alone. The driver refused nothing, the hub row read
    # 'success', and the post-walk probe could even clear
    # `codegraph_embed_resync_pending` for work that never ran. Same
    # defence-in-depth shape as the stale-image gate above (the spawn and
    # the deferral dispatcher gate too, and the MANUAL `--run-resync` path
    # converges HERE): refuse BEFORE the analyzer is asked, keep/record the
    # deferral, and give the hub the one honest non-success terminal status
    # its /terminal route accepts ("failed" — there is no "blocked"). A
    # backend that goes down BETWEEN this pre-check and the analyzer's own
    # probe is caught AFTER the walk by the soft-skip convergence below
    # (v0.2.105 fix round — the review's race, now closed, not claimed).
    # `code_backend_down_waiting` waits for a running-but-starting container
    # first (the v0.2.104 tolerance), so a container still loading a model
    # does not trip this gate.
    down, _down_container_used = code_backend_down_waiting(project_name)
    if down is not None:
        print(
            f"[resync-driver] code-embedding backend unreachable ({down}) — "
            "NOT running the analyzer; the resync stays owed",
            flush=True,
        )
        _record_backend_down_deferral(
            repo_root, project_name, driver_resume_command(
                _python_exe.resolve_or_current(), Path(repo_root),
                Path(analyzer_path), project_name,
                index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
            ), backend=down,
        )
        # #31 discipline, same as the stale-image refusal: a hub row this
        # driver's spawn may have registered must not be left to the
        # pid-aliveness reconciler's false "died before completing" verdict.
        # Soft-fail as everywhere: observability never gates the exit.
        try:
            _report_terminal_to_hub(
                project_name,
                "failed",
                repo_root=repo_root,
                files_analyzed=0,
                duration_ms=0,
                error_message=(
                    f"code-embedding backend unreachable ({down}) — analysis "
                    "skipped, the resync stays owed (retried once the "
                    "backend answers)"
                ),
            )
        except Exception as exc:  # noqa: BLE001 — observability, never a gate
            logger.debug("resync driver: backend-down report raised: %s", exc)
        return 0

    # v0.2.96 (M-2, register issue 8): the exposure heal — the walk below is
    # the "next resync under a non-stale image" the queued one-time bump
    # waits for.  Runs BEFORE the pre-walk owed probe so the demoted rows are
    # counted as the progress baseline they are.  Soft-fail: a heal failure
    # never blocks the ordinary resync (the marker simply stays owed).
    exposure_heal_ok = False
    try:
        exposure_heal_ok = _maybe_run_exposure_heal(Path(repo_root), project_name)
    except Exception as exc:  # noqa: BLE001 — heal must never block the walk
        print(f"[resync-driver] exposure heal raised (soft-fail): {exc}",
              flush=True)

    # v0.2.102 (W1-C S4): the one-time vectorless-row audit — BEFORE the
    # pre-walk owed probe, so the rows it demotes are counted as owed work
    # this walk then re-embeds. Soft-fail: never blocks the walk.
    try:
        _maybe_run_vectorless_audit(project_name, analyzer_path=Path(analyzer_path))
    except Exception as exc:  # noqa: BLE001 — audit must never block the walk
        print(f"[resync-driver] vectorless audit raised (soft-fail): {exc}",
              flush=True)

    # v0.2.84 (D4/P1): pre-analyze identity sweep. Mirrors the Rust pre-build
    # rationale (codegraph.rs::migrate_stale_identities_for_build): migrate any
    # stale ``project`` identity onto the canonical prefix BEFORE the full walk
    # so a ``--prune-stale`` pass cannot reap old-identity rows and so we never
    # keep two writers. Probe-first + soft-fail inside the helper — a no-op when
    # the prefix is already single-identity (the common converged case pays one
    # cheap aggregate). Never gates the analyzer.
    try:
        identity_sweep_if_stale(Path(repo_root), project_name)
    except Exception as exc:  # noqa: BLE001 — sweep must never block the walk
        print(f"[resync-driver] identity sweep raised (soft-fail): {exc}",
              flush=True)

    # v0.2.91 (WP-C): the PRE-walk owed count. Compared against the post-walk
    # count it is the honest "did this walk make ANY progress?" signal — and
    # when it did not, the ledger entry names the stuck identities instead of
    # only counting them. Cheap in the converged steady state (the per-collection
    # aggregate short-circuits at zero); this path only runs inside the detached
    # driver, which the owed gate already decided has work to do. Soft-fail: an
    # unavailable pre-probe simply disables the no-progress branch.
    #
    # v0.2.107 (CG-3, revision heal): a run that is neither forced (an
    # extractor-generation rung needs every file), nor pruning, nor owed a
    # code-model slot fill (the analyzer's whole-graph walk fills the new
    # model's vector on EVERY row, current ones included) takes the count
    # as a HEAL PLAN — the same cursor pass lists the owed rows' files, and
    # only those files are re-extracted (`vco_lib.codegraph_revision_heal`).
    # On any doubt the plan runs nothing and the verifier below keeps the
    # heal owed.
    heal_plan = None
    if force_rewalk or prune_stale or _code_model_fill_owed(project_name):
        try:
            pre_counts = count_stale_rows(
                project_name,
                analyzer_path=Path(analyzer_path),
                repo_root=Path(repo_root),
                index_dot_claude=index_dot_claude,
            )
        except Exception as exc:  # noqa: BLE001 — never gate the walk on the probe
            print(f"[resync-driver] pre-walk probe raised: {exc}", flush=True)
            pre_counts = None
    else:
        heal_plan = _plan_revision_heal(
            project_name, Path(repo_root), Path(analyzer_path), index_dot_claude,
        )
        pre_counts = heal_plan.counts
        if heal_plan.verdict == _revheal.NOTHING_OWED and _cleanup_sweep_owed(
                project_name, Path(repo_root)):
            # No owed row, but primary rows of deleted files (at the current
            # revision) wait for the whole-repo walk's deleted-file sweep —
            # the work the spawn gate launched this driver for.
            print(
                "[resync-driver] no revision-owed row; deleted-file rows owe "
                "the whole-repo walk's sweep — running it",
                flush=True,
            )
            heal_plan = None
    heal_list: Optional[Path] = None
    if heal_plan is not None and heal_plan.runs_analyzer:
        heal_list = _revheal.write_list_file(Path(repo_root), heal_plan.files)
        if heal_list is None:
            heal_plan.verdict = _revheal.UNDETERMINABLE
            heal_plan.reason = "the file list could not be written"
    if heal_plan is not None and not heal_plan.runs_analyzer:
        print(
            f"[resync-driver] revision heal: {heal_plan.describe()} — no "
            "analyzer run; nothing changed, nothing deleted",
            flush=True,
        )
        _report_skip_to_hub(
            project_name, repo_root,
            f"revision heal: nothing re-extracted ({heal_plan.verdict}"
            + (f": {heal_plan.reason}" if heal_plan.reason else "") + ")",
        )
        return _verify_resync_outcome(
            project_name, Path(repo_root), Path(analyzer_path),
            index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
            rc="not run", pre_counts=pre_counts,
            exposure_heal_ok=exposure_heal_ok,
            python_exe=_python_exe.resolve_or_current(),
        )

    # v0.2.94: the ONE resolver, not `sys.executable`. This process was itself
    # spawned with a preflighted venv python by `spawn_background_resync`, so
    # `sys.executable` is normally already right — but `--run-resync` is also a
    # documented MANUAL entry point, and "normally already right" is what the
    # 2026-09-09 defect was made of. `resolve_or_current` prefers the ladder and
    # falls back to this interpreter, so it can only ever improve the answer.
    argv = [
        _python_exe.resolve_or_current(), str(analyzer_path), str(repo_root),
        "--project", project_name,
    ]
    if heal_list is not None and heal_plan is not None:
        # The revision heal: ONE scoped run over the owed files.
        # `--revision-heal` bypasses the per-file gate for them (every listed
        # file owns an owed row) and keeps the rows of a listed file that
        # vanished meanwhile (never a delete on a missing file).
        print(f"[resync-driver] revision heal: {heal_plan.describe()}", flush=True)
        argv += ["--only-files-from", str(heal_list), "--revision-heal"]
    if prune_stale:
        argv.append("--prune-stale")
    # v0.2.92: the extractor-generation re-index needs the analyzer's per-FILE
    # skip gate bypassed (an extractor-only fix leaves every file hash
    # unchanged, so every signal says "skip"). Travels as EXPLICIT ARGV across
    # both process hops rather than ambient env — the env var remains supported
    # by `resolve_force_rewalk` for manual invocation, but no VCO code path
    # relies on inheritance any more.
    if force_rewalk:
        argv.append("--force-rewalk")
    print(f"[resync-driver] running: {' '.join(argv)}", flush=True)
    analyzer_started = time.monotonic()
    start_error: Optional[str] = None
    # v0.2.103: the walk itself goes through the ONE per-project walk claim
    # (vco_lib.codegraph_walk) — the driver claim above serialises DRIVERS,
    # but launcher-spawned walks never take it, and a driver walk racing a
    # launcher ``--prune-stale`` walk of the same project was the 2026-10-14
    # field defect (double GPU load + prune racing inserts). A held claim
    # means another walk (launcher build / Re-analyze / extras sync / CLI) is
    # running RIGHT NOW: skip this run — never queue, never kill, never wait
    # on a walk that may legitimately run for hours. The ledger stays as it
    # is; the concurrent walk's own completion converges it, exactly the
    # driver-claim skip's accepted posture above. The revision heal's scoped
    # --only-files-from run takes the same claim (v0.2.107): it is this
    # driver's walk, never a second one beside it.
    from vco_lib.codegraph_walk import WalkAlreadyRunning, walk_claim

    try:
        with walk_claim(project_name), _walk_progress_channel(project_name, repo_root):
            rc = subprocess.run(argv, cwd=str(repo_root)).returncode  # noqa: S603
    except WalkAlreadyRunning:
        _revheal.drop_list_file(heal_list)
        print(
            f"[resync-driver] {project_name}: another code-graph walk is "
            f"already running for this project — skipping this run (no twin "
            f"walks); the running walk's own completion converges the ledger",
            flush=True,
        )
        # v0.2.103 (review R1-2), the #31 discipline the stale-image refusal
        # ~100 lines above already follows: when THIS driver's own
        # registration (``run_resync_and_verify``) took the row, the build row
        # carries this pid, and without a terminal write the pid-aliveness
        # reconciler would later false-fail it ("a success-exit and a
        # mid-run death are indistinguishable from pid-gone alone"). When the
        # running walk re-registered the row under its own pid, the hub's pid
        # guard makes this report a no-op — it finalizes ONLY a still-running
        # row with this exact pid. Soft-fail as everywhere: observability
        # never gates the exit.
        # v0.2.106: the SKIP is not a failure, so it is reported as one of
        # the hub's NON-failure terminal states ("skipped"). Before this the
        # driver posted "failed" for a walk that never ran beside a healthy
        # twin, and every "Update all" log read
        #   "… skipping this run (no twin walks) … reported terminal 'failed'"
        # — a red row for a project whose graph was in fact being rebuilt.
        # Fix round 1 (U1-2): whose row this closes. A LIVE twin's running
        # row is never taken by this driver's registration (the hub
        # refuses to supersede a launcher build with a fresh heartbeat or a
        # detached walk whose pid is alive), so for a launcher build /
        # Re-analyze twin this report matches nothing and that walk's own
        # row keeps showing its progress and outcome. A twin that keeps no
        # row (a CLI walk) leaves this driver's own registered row, which is
        # closed here as skipped — an accurate account of THIS run.
        _report_skip_to_hub(
            project_name, repo_root,
            "another code-graph walk is already running for this project — "
            "this run was skipped, not failed",
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[resync-driver] analyzer failed to start: {exc}", flush=True)
        start_error = f"could not start the analyzer: {exc}"
        rc = -1
    _revheal.drop_list_file(heal_list)
    analyzer_duration_ms = int((time.monotonic() - analyzer_started) * 1000)

    # v0.2.105 (fix round): the POST-WALK half of the backend-reachability
    # gate — the race the pre-check above cannot close. A backend that went
    # down between the pre-check and the analyzer's own probe lets the
    # analyzer SOFT-SKIP with exit 0, which by exit code alone reads as
    # success; the one honest signal is its "Code-graph analysis skipped"
    # line in THIS run's shared log (stderr is captured there, and the log
    # file is fresh per spawn, so an earlier run cannot match). Converge on
    # the same refusal posture as the pre-check — the driver-time
    # `codegraph_embed_resync_pending` flavour is recorded/refreshed (the
    # work stays owed), the hub row is closed "failed" (never "success"),
    # the code-summary rider and the post-walk probes do not run for a walk
    # that analyzed nothing — and return 0 like every refusal here.
    if (start_error is None and rc == 0
            and _log_says_analysis_skipped(log_path, _TERMINAL_LOG_SCAN_MAX_BYTES)):
        _down_late, _ = code_backend_down_waiting(project_name)
        print(
            "[resync-driver] the analyzer SOFT-SKIPPED (embedding backend "
            "unreachable after the spawn"
            + (f": {_down_late}" if _down_late else "")
            + ") — the resync stays owed",
            flush=True,
        )
        _record_backend_down_deferral(
            repo_root, project_name, driver_resume_command(
                _python_exe.resolve_or_current(), Path(repo_root),
                Path(analyzer_path), project_name,
                index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
            ), backend=_down_late or "",
        )
        try:
            _stats_late, _tail_late = _collect_terminal_stats(log_path)
            _report_terminal_to_hub(
                project_name,
                "failed",
                repo_root=repo_root,
                files_analyzed=0,
                duration_ms=analyzer_duration_ms,
                error_message=(
                    "analyzer soft-skipped: the code-embedding backend was "
                    "unreachable, nothing was analyzed — the resync stays "
                    "owed (retried once the backend answers)"
                ),
                log_tail=_tail_late,
            )
        except Exception as exc:  # noqa: BLE001 — observability, never a gate
            logger.debug("resync driver: soft-skip report raised: %s", exc)
        return 0

    # v0.2.100 WP-13: the code-summary rider starts only now, after the
    # analyzer exited — the rows it reads are the ones this walk wrote.
    if start_error is None:
        spawn_code_summary_after_walk(
            project_name, Path(repo_root), Path(analyzer_path), log_path=log_path,
        )

    # v0.2.91 (#31): TERMINAL report — the completion half of the R-4 spawn
    # registration. The analyzer's completion is known exactly here (rc is
    # final; its end-of-walk summary lines are flushed to the shared log), so
    # this is where the build row finalizes. Placed BEFORE the post-walk
    # probes: the probes serve the resync LEDGER (convergence), not the build
    # row, and must never delay or gate the terminal status. Soft-fail
    # throughout — the reporter never changes the driver's exit.
    try:
        stats, log_tail = _collect_terminal_stats(log_path)
        terminal_status = _terminal_status_for(rc, stats.get("prune_failures"))
        error_message = start_error
        if error_message is None and terminal_status == "failed":
            error_message = (
                f"analyzer exited {rc}; see the resync log for details"
            )
        _report_terminal_to_hub(
            project_name,
            terminal_status,
            repo_root=repo_root,
            # Mirror the launcher-spawned reader: a FAILED run's count is 0
            # (nothing trustworthy was inserted); success/partial carry the
            # parsed count, or omit it when the line wasn't found.
            files_analyzed=(
                0 if terminal_status == "failed" else stats.get("files_analyzed")
            ),
            duration_ms=analyzer_duration_ms,
            error_message=error_message,
            log_tail=log_tail,
            analyzed_commit=stats.get("analyzed_commit"),
        )
    except Exception as exc:  # noqa: BLE001 — observability, never a gate
        logger.debug("codegraph resync: terminal report raised: %s", exc)

    return _verify_resync_outcome(
        project_name, Path(repo_root), Path(analyzer_path),
        index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
        rc=rc, pre_counts=pre_counts, exposure_heal_ok=exposure_heal_ok,
        python_exe=argv[0],
    )


def _plan_revision_heal(
    project_name: str, repo_root: Path, analyzer_path: Path, index_dot_claude: bool,
) -> "_revheal.HealPlan":
    """The driver's revision heal plan (v0.2.107): the pre-walk owed count
    (:func:`count_stale_rows`) also lists the owed rows' files, and
    :func:`vco_lib.codegraph_revision_heal.plan_revision_heal` picks the ones
    this checkout may re-extract. Never raises."""

    def _count(paths: set) -> Optional[dict]:
        return count_stale_rows(
            project_name, analyzer_path=analyzer_path, repo_root=repo_root,
            index_dot_claude=index_dot_claude, owed_paths=paths,
        )

    return _revheal.plan_revision_heal(repo_root, _count)


def _code_model_fill_owed(project_name: str) -> bool:
    """A selected code model whose slot is still being filled needs the
    whole-graph walk (:func:`vco_lib.code_embed_model.fill_owed`, which reads
    an unreadable state as "not owed"); a scoped heal run would only hand the
    fill back to a new driver."""
    try:
        from vco_lib.code_embed_model import fill_owed

        return bool(fill_owed(project_name))
    except Exception as exc:  # noqa: BLE001 — never crash the child
        logger.debug("resync driver: code-model fill read failed: %s", exc)
        return False


def _cleanup_sweep_owed(project_name: str, repo_root: Path) -> bool:
    """True only on a POSITIVE count of deleted-file primary rows
    (:func:`count_cleanup_owed_rows`); unknown → False (no walk, no sweep)."""
    try:
        owed = count_cleanup_owed_rows(project_name, repo_root=repo_root)
    except Exception as exc:  # noqa: BLE001 — probe must never crash the child
        print(f"[resync-driver] cleanup-owed probe raised: {exc}", flush=True)
        return False
    return bool(owed and owed > 0)


def _verify_resync_outcome(
    project_name: str,
    repo_root: Path,
    analyzer_path: Path,
    *,
    index_dot_claude: bool,
    force_rewalk: bool,
    rc: object,
    pre_counts: Optional[dict],
    exposure_heal_ok: bool,
    python_exe: str,
) -> int:
    """Steps 3-4 of the driver (moved out of
    :func:`_run_resync_and_verify_slotted` in v0.2.107 so the revision heal's
    no-run outcomes reach the same verifier): re-probe the owed rows, clear
    the ledger entry on a positive zero, otherwise record the one-time
    unconverged entry. ``rc`` is the analyzer's exit status, or ``"not run"``.
    Always returns 0."""
    try:
        counts = count_stale_rows(
            project_name,
            analyzer_path=Path(analyzer_path),
            repo_root=Path(repo_root),  # R3: exclude orphan (deleted-file) rows
            index_dot_claude=index_dot_claude,  # P1b-1: same gate as the spawn
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[resync-driver] post-walk probe raised: {exc}", flush=True)
        counts = None

    # Printed (the orphan entry below): the shell-aware TARGETED command —
    # v0.2.105 (prune lane): never `resume_cmd + " --prune-stale"` (that
    # form deleted enabled extra folders' rows; the 2026-10-29 incident).
    # v0.2.103 (defect 7): "0 stale rows" must not hide provable orphan
    # CodeInteraction rows — count_stale_rows classifies pathless rows
    # purgeable (no re-walk converges them), and pre-fix they also survived
    # every prune. R12-F4: the orphan condition is recorded AFTER the
    # ordinary converged discharge (exposure heal + persisted-entry clear),
    # under its OWN action_required condition id — a manual --prune-stale
    # walk is the only thing that clears it, so it must never ride the
    # auto-retryable resync entry (the retry would burn full walks that
    # cannot remove orphans). None (undeterminable) is conservative: no
    # record, no clear — the next walk's post-walk probe re-checks.
    orphan_interactions = None
    try:
        orphan_interactions = count_orphan_interaction_rows(
            project_name, repo_root=Path(repo_root))
    except Exception as exc:  # noqa: BLE001 — probe must never crash the child
        print(f"[resync-driver] orphan-interaction probe raised: {exc}", flush=True)
    if counts is not None and sum(counts.values()) == 0:
        # The probe is authoritative for the ledger's "owed" semantic —
        # converged even when the analyzer exit code was non-zero (rc is
        # still logged above for the record).
        print(f"[resync-driver] converged: 0 stale rows (analyzer exit {rc})",
              flush=True)
        # v0.2.96 (M-2): positive convergence is the ONLY clear for the
        # one-time exposure marker — and only when the heal's demote itself
        # positively succeeded (`exposure_heal_ok`).  A zero stale count
        # AFTER the demote means every demoted row was re-embedded through
        # the non-stale service and re-stamped: the owed bump is discharged.
        if exposure_heal_ok:
            try:
                from vco_lib import code_embed_exposure as _exposure

                if _exposure.clear_exposure_bump(project_name):
                    print(
                        "[resync-driver] exposure heal converged — one-time "
                        "re-embed marker cleared",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001 — a stuck marker re-heals
                logger.warning(
                    "resync driver: could not clear exposure marker: %s", exc
                )
        _resolve_persisted_resync_deferral(repo_root)
        if orphan_interactions:
            print(
                f"[resync-driver] {orphan_interactions} provable orphan "
                "CodeInteraction row(s) remain (no file_path, no reference "
                "at all or only dangling ones) — the targeted orphan-cleanup "
                "command recorded below removes exactly those rows (action "
                "required; never automatic)",
                flush=True,
            )
            _record_orphan_interactions_deferral(
                repo_root, project_name, orphan_interactions,
                orphan_cleanup_command(project_name, Path(repo_root)),
            )
        elif orphan_interactions == 0:
            _resolve_orphan_interactions_deferral(repo_root)
        return 0
    stale_desc = (
        str(sum(counts.values())) if counts is not None else "unverifiable"
    )
    # v0.2.82 (WP-2 task 3): report WHY the remaining rows are owed —
    # embed_owed (a re-walk re-embeds) vs stamp_owed (a cheap metadata patch).
    # Reporting ONLY: the owed-gate semantics are unchanged (stamp-owed still
    # counts as owed above). Soft-fail — a report-split failure never changes
    # the driver's exit or the ledger entry.
    split_desc = ""
    if counts is not None and sum(counts.values()) > 0:
        try:
            # v0.2.91 (WP-C): repo_root + index_dot_claude make the split agree
            # with the owed gate above (pre-WP-C it counted RAW revision-stale
            # rows — extra-path clones and orphans included — so the line read
            # "stale rows: 12, embed_owed=1896").
            split = classify_stale_kinds(
                project_name, analyzer_path=Path(analyzer_path),
                repo_root=Path(repo_root), index_dot_claude=index_dot_claude,
            )
            if split is not None:
                split_desc = (
                    f", embed_owed={split.get('embed_owed', 0)} "
                    f"stamp_owed={split.get('stamp_owed', 0)}"
                )
        except Exception as exc:  # noqa: BLE001 — reporting must not crash the child
            logger.debug("resync driver: stale-kind split failed: %s", exc)

    # v0.2.91 (WP-C): NO-PROGRESS branch — the walk ran and the owed set is
    # byte-identical to the pre-walk one. Name the stuck rows (log + ledger)
    # so the condition is diagnosable without hand-querying Weaviate.
    stuck: Optional[list] = None
    no_progress = (
        counts is not None
        and pre_counts is not None
        and sum(counts.values()) > 0
        and counts == pre_counts
    )
    if no_progress:
        try:
            stuck = list_owed_row_identities(
                project_name,
                repo_root=Path(repo_root),
                analyzer_path=Path(analyzer_path),
                index_dot_claude=index_dot_claude,
            )
        except Exception as exc:  # noqa: BLE001 — diagnosis must not crash the child
            logger.debug("resync driver: owed-identity listing failed: %s", exc)
            stuck = None
        for ident in (stuck or []):
            print(
                "[resync-driver] stuck row: "
                f"{ident.get('collection', '?')} {ident.get('uuid', '?')} "
                f"{ident.get('full_name') or '-'} ({ident.get('path') or '-'})",
                flush=True,
            )
    print(
        f"[resync-driver] NOT converged (analyzer exit {rc}, "
        f"stale rows: {stale_desc}{split_desc}"
        f"{', NO PROGRESS since the previous walk' if no_progress else ''})",
        flush=True,
    )
    # v0.2.104 (G5): the DRIVER, not the bare walk (`resume_cmd`) — its
    # post-walk probe is what clears this entry once the rows converge.
    _record_unconverged_deferral(
        repo_root, project_name, counts, driver_resume_command(
            python_exe, Path(repo_root), Path(analyzer_path), project_name,
            index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
        ), stuck,
    )
    return 0


#: Code-graph classes whose rows the identity engine cannot migrate (identity
#: key unreconstructable from stored props) — excluded from the probe's
#: positive count. MUST MATCH ``codegraph_vector_copy._identity_key_for_row``
#: (the bases for which it always returns ``None``).
_IDENTITY_UNMIGRATABLE_BASES = frozenset({"CodeInteraction"})


def _probe_stale_identity_count(
    client, prefix: str, canonical: str,
) -> Optional[int]:
    """Cheap gate for :func:`identity_sweep_if_stale`: how many of the 5
    ``<prefix>_<base>`` classes hold a row whose ``project`` ≠ ``canonical``.
    v0.2.107 CG-1: each class is asked with a one-row, property-free filtered
    read (an existence check — the caller only distinguishes zero from
    non-zero), never a filtered Aggregate. ``None`` when the probe is
    undeterminable on EVERY class (Weaviate down / prefix unresolvable) so the
    caller never treats "can't tell" as "converged". ``0`` means every class
    positively reported no stale row.

    Soft-fail per class: a read error on one class does not poison the
    others (it contributes ``undeterminable``, not ``0``) — EXCEPT when that
    class positively lacks the ``project`` property (v0.2.102 S16-4): then the
    probe returns ``None`` so the caller runs the sweep, which adds it.
    """
    try:
        from weaviate.classes.query import Filter
    except Exception as exc:  # noqa: BLE001 — no client lib → undeterminable
        logger.warning("identity sweep probe: Filter unavailable: %s", exc)
        return None
    any_determinable = False
    total = 0
    # v0.2.102 (S16-4): a class that LACKS `project` cannot be probed at all
    # (the filter errors). Reading that as "this class is undeterminable" let
    # the other four classes' zeros return 0 — so the sweep, whose
    # property-aware ensure exists precisely for this class, never ran. A
    # positively project-less class makes the whole probe undeterminable
    # (None) → the caller runs the sweep → the sweep ensures + backfills.
    lacks_identity_property = False
    for base in _CODEGRAPH_BASES:
        coll_name = f"{prefix}_{base}"
        coll, status = _open_collection(client, coll_name, "identity sweep probe")
        if status == _COLL_ABSENT:
            # Absent class = zero stale rows there (positively determinable).
            any_determinable = True
            continue
        if status == _COLL_ERROR:
            continue  # undeterminable for this class; `any_determinable` unset
        if base in _IDENTITY_UNMIGRATABLE_BASES:
            # The engine LEAVES these rows (their identity key is not
            # reconstructable — `codegraph_vector_copy._identity_key_for_row`),
            # so a stale-identity row here would keep the probe positive and
            # re-run a sweep that can never move it, on every update. They
            # converge when their file re-walks. Only the property's ABSENCE
            # matters here: it is what the sweep can fix (W1-C review nit).
            try:
                if "project" not in {p.name for p in coll.config.get().properties}:
                    lacks_identity_property = True
                else:
                    any_determinable = True
            except Exception:  # noqa: BLE001 — schema unreadable → undeterminable
                pass
            continue
        try:
            probe = coll.query.fetch_objects(
                filters=Filter.by_property("project").not_equal(canonical),
                limit=1, return_properties=[],
            )
            any_determinable = True
            if getattr(probe, "objects", None):
                total += 1
        except Exception as exc:  # noqa: BLE001 — one class undeterminable
            logger.debug(
                "identity sweep probe: read %s failed: %s", coll_name, exc
            )
            try:
                if "project" not in {p.name for p in coll.config.get().properties}:
                    lacks_identity_property = True
            except Exception:  # noqa: BLE001 — schema unreadable → stays undeterminable
                pass
            continue
    if lacks_identity_property:
        return None
    return total if any_determinable else None


def identity_sweep_if_stale(
    repo_root: Path, project_name: str,
) -> int:
    """v0.2.84 (D4/P1): migrate any STALE code-graph ``project`` identity for
    ``project_name`` onto its canonical prefix, if (and only if) stale rows
    exist. Returns the number of rows moved+deduped (0 when nothing was stale).

    Owned by the root's install.py --update flow (via the thin shim
    ``install._trigger_codegraph_identity_sweep``) AND run pre-analyze inside
    :func:`run_resync_and_verify`. Distinct from the R-6 embed-resync gate:
    identity-stale rows can be embed-revision-CURRENT (a renamed project's rows
    carry the old ``project`` value but a fresh ``embed_revision``), so the
    owed-probe would report "not owed" while the dual identity persists — this
    is exactly why the sweep must run UNCONDITIONALLY, not behind that gate.

    Mechanism (all in :mod:`vco_lib.codegraph_vector_copy`, the ONE identity
    engine): resolve the canonical prefix → cheap filtered-aggregate probe
    (``project != canonical``) → only on a POSITIVE-nonzero probe run the real
    :func:`~vco_lib.codegraph_vector_copy.sweep_stale_identities`. Soft-fail
    throughout — a missing helper / Weaviate-down / prefix-unresolvable
    condition logs and returns 0 (never crashes the caller; never guesses).

    On a real migration (moved+deduped > 0) it records an auto-resolution audit
    row (``codegraph_identity_migrated``) so the healing leaves a visible trail
    — a loud log line + a JSONL entry under ``<repo_root>/.claude/logs``.
    """
    if not project_name:
        return 0
    try:
        from vco_lib.codegraph_vector_copy import sweep_stale_identities
    except Exception as exc:  # noqa: BLE001 — missing helper must not wedge caller
        logger.warning("identity sweep: engine unavailable: %s", exc)
        return 0

    prefix = _collection_prefix(project_name)
    if not prefix:
        # Prefix unresolvable → do NOTHING (never guess a prefix — the
        # conservative default the whole module already uses).
        return 0
    # For code-graph the analyzer stamps ``project == <collection prefix>`` (the
    # canonical identity), so the sweep's ``canonical`` IS the prefix here.
    canonical = prefix

    client = _build_client()
    if client is None:
        return 0
    moved_deduped = 0
    try:
        probe = _probe_stale_identity_count(client, prefix, canonical)
        if probe == 0:
            # Positively single-identity — cheap converged path, no scan/migrate.
            logger.info(
                "identity sweep: %s already single-identity (%r) — nothing owed",
                prefix, canonical,
            )
            return 0
        # probe is None (undeterminable) OR > 0: fall through to the engine.
        # The engine's own enumerate scan is the authoritative discovery; on an
        # undeterminable probe we proceed (conservative: never skip on
        # uncertainty), on a positive probe we know there is work.
        summaries = sweep_stale_identities(
            prefix, canonical, client=client, dry_run=False,
        )
        moved = sum(s.moved for s in summaries)
        deduped = sum(s.deduped for s in summaries)
        left = sum(s.left for s in summaries)
        failures = sum(s.failures for s in summaries)
        moved_deduped = moved + deduped
        if summaries:
            logger.info(
                "identity sweep: %s — %d identit%s migrated onto %r "
                "(moved=%d deduped=%d left=%d failures=%d)",
                prefix, len(summaries), "y" if len(summaries) == 1 else "ies",
                canonical, moved, deduped, left, failures,
            )
        if moved_deduped > 0:
            # B-F9 (no silent mutations): a real identity migration is a healing
            # action on the user's data — record the audit trail.
            try:
                from vco_lib.deferral_emit import record_auto_resolution
                record_auto_resolution(
                    Path(repo_root),
                    "codegraph_identity_migrated",
                    action="migrated stale code-graph identity",
                    detail=(
                        f"prefix={prefix} → canonical={canonical}: "
                        f"moved={moved} deduped={deduped} left={left} "
                        f"failures={failures}"
                    ),
                    log=logger,
                )
            except Exception as exc:  # noqa: BLE001 — audit is best-effort
                logger.warning(
                    "identity sweep: could not record auto-resolution: %s", exc
                )
    except Exception as exc:  # noqa: BLE001 — sweep must never crash the caller
        logger.warning("identity sweep: raised (soft-fail): %s", exc)
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    return moved_deduped


def _write_spawn_header(
    log_handle,
    *,
    project_name: Optional[str] = None,
    python_exe: Optional[str] = None,
    cwd: Optional[object] = None,
    argv: Optional[list] = None,
) -> None:
    """Write the per-spawn log header — the ONE home for those lines (v0.2.94).

    Called twice per spawn because the argv is not final until the `--log-path`
    flag has been appended, and the file must be open before that: once with the
    identity block (project / timestamp / interpreter / cwd), once with the
    executed argv. Passing only the parts you have keeps that a single writer
    rather than two inline copies drifting apart.

    Why these lines exist: the 2026-09-09 incident was diagnosable only by
    re-deriving the spawn chain from source, because the log recorded the
    child's OUTPUT and nothing about how it was started. One line naming the
    interpreter would have ended it immediately.

    RAISES on a write failure — deliberately. The FIRST call is what proves the
    freshly-opened handle is usable, and its caller's ``except`` is the existing
    degrade-to-DEVNULL path (v0.2.73 R-5); swallowing here would keep a handle
    the children then inherit and cannot write to. The second call, whose
    failure is merely cosmetic, catches for itself.
    """
    parts: list[str] = []
    if project_name is not None:
        parts.append(
            f"# codegraph resync for {project_name} — spawned "
            f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
        )
    if python_exe is not None:
        parts.append(f"# interpreter: {python_exe}\n")
    if cwd is not None:
        parts.append(f"# cwd: {cwd}\n")
    if argv is not None:
        parts.append("# argv: " + " ".join(shlex.quote(a) for a in argv) + "\n")
    if not parts:
        return
    log_handle.write("".join(parts).encode())
    log_handle.flush()


def spawn_background_resync(
    repo_root: Path,
    project_name: str,
    *,
    python_exe: Optional[str] = None,
    code_embed_url: Optional[str] = None,
    check_service: bool = True,
    check_owed: bool = True,
    force_rewalk: bool = False,
    index_dot_claude: bool = True,
    wait_for_starting_backend: bool = False,
) -> ResyncTriggerResult:
    """Launch the BACKGROUND resync driver for ``repo_root``.

    The driver (:func:`run_resync_and_verify`) heals revision-owed rows by
    re-extracting ONLY the files that own them (v0.2.107 revision heal, one
    scoped analyzer run; :mod:`vco_lib.codegraph_revision_heal`); with
    ``force_rewalk`` (an extractor-generation rung) it runs the whole-repo
    walk, whose per-entity gates still keep unchanged rows from re-embedding.
    This is the host-agnostic, revision-based resync (it re-embeds the root
    project too, not just non-root projects).

    Non-blocking: the analyzer is spawned detached via ``Popen`` and this
    function returns immediately with ``status="launched"``. NO global timeout
    is imposed — the analyzer self-guards per embed request.

    Degrade path: when ``check_service`` and the code-embed service is down, we
    do NOT spawn (a re-embed would fail). We return ``status="deferred"`` with a
    :class:`DeferralEntry` for the caller to record; the update still succeeds.

    ``wait_for_starting_backend`` (v0.2.104, install.py's update trigger): a
    backend whose container is running but not answering yet is waited for
    (:func:`code_backend_down_waiting`) instead of deferring on one instant
    probe — the update that just restarted the container must not defer the
    resync while the model loads. Off by default: a scoped walk's hand-off
    must never block on it.

    Never raises: precondition failures (missing analyzer/python, empty project
    name, spawn error) return a ``skipped``/``deferred`` result with a message.
    """
    if not project_name:
        return ResyncTriggerResult(
            status="skipped", message="no project name — cannot target collections"
        )

    # P5 (v0.2.91): explicit spawn kill-switch, checked BEFORE the per-spawn log
    # file is created and before ANY Popen.
    #
    # Why it exists: the 2026-08-27 perf audit found 17 `resync-TProj-*.log`
    # files a day in the user's REAL `~/.vct/logs/` — pytest fixtures reaching
    # this function and depositing spawn records (and, where Popen was not
    # faked, real detached venv children) into the production state dir. Test
    # traffic in a production stream is not cosmetic: it is exactly the noise
    # that made the perf audit's own numbers untrustworthy.
    #
    # It is a REAL operator knob, not a test-only hatch: CI runners, air-gapped
    # installs, and users who want codegraph walks strictly on-demand all want
    # "never spawn a background analyzer". `tests/conftest.py` sets it for the
    # whole suite (with an explicit opt-out list for the tests that assert
    # spawn behaviour) — the same convention as RL_HUB_POST_DISABLED.
    if _truthy_env("VCT_RESYNC_SPAWN_DISABLED"):
        return ResyncTriggerResult(
            status="skipped",
            message="background resync spawn disabled via VCT_RESYNC_SPAWN_DISABLED",
        )

    analyzer = _resolve_analyzer(repo_root)
    if analyzer is None:
        return ResyncTriggerResult(
            status="skipped",
            message=f"analyze_code_graph.py not found under {repo_root}",
        )

    # v0.2.94: the interpreter comes from the ONE resolver, never from
    # `sys.executable`. THE FIELD DEFECT (2026-09-09): the launcher spawns the
    # bundle update with a bare PATH `python3`, so `sys.executable` inside
    # `project_init` was `/usr/bin/python3`; every detached child here inherited
    # it and died with `ModuleNotFoundError: No module named 'vco_lib'` in a log
    # nobody reads, while this function returned "launched".
    if python_exe:
        py: str = str(python_exe)
    else:
        resolved = _python_exe.resolve_vco_lib_python_or_none()
        if resolved is None:
            return ResyncTriggerResult(
                status="failed",
                message=(
                    "no Python interpreter able to import vco_lib + weaviate "
                    "was found — the orchestrator venv is missing or broken; "
                    "re-run `python install.py --update` from the orchestrator "
                    "root. NOT spawning a background walk that would only die "
                    "in a log file."
                ),
            )
        py = str(resolved)

    # R-5 rider (A-1): quote every part — the command lands verbatim in
    # UPDATE_DEFERRED.md and must survive paths containing spaces.
    # v0.2.104 (G5): the DRIVER command (see `driver_argv`) — the bare
    # analyzer walk this used to print never clears the entry it is printed in.
    resume_cmd = driver_resume_command(
        py, Path(repo_root), analyzer, project_name,
        index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
    )

    # R-6 (v0.2.73): gate on OWED WORK, not on "--update happened". Pre-fix,
    # every update spawned a full background walk regardless of whether any
    # row needed a re-embed. Skip ONLY on a POSITIVE zero — an undeterminable
    # probe (Weaviate down, prefix unresolvable) proceeds like before
    # (conservative default: never skip on uncertainty).
    if check_owed:
        try:
            stale_counts = count_stale_rows(
                project_name,
                analyzer_path=analyzer,
                repo_root=repo_root,  # R3: exclude orphan (deleted-file) rows
                index_dot_claude=index_dot_claude,  # P1b-1 classifier gate
            )
        except Exception as exc:  # noqa: BLE001 — probe must never block
            logger.warning("codegraph resync: owed-probe raised: %s", exc)
            stale_counts = None
        if stale_counts is not None and sum(stale_counts.values()) == 0:
            # A1 (v0.2.76 / CG-4): a positive-zero embed-stale count does NOT
            # mean "nothing owed". A file deleted from disk while its rows were
            # at the current revision leaves them embed-converged (classify_row
            # → not_owed, correctly), so the stale count is 0 — but those rows
            # still serve stale search results until the analyzer's whole-repo
            # CG-4 sweep purges them, and the gate would never spawn the
            # analyzer for a pure deletion. Before short-circuiting not_owed,
            # probe for such deleted-primary rows; ANY positive count means the
            # sweep is owed → fall through to spawn (the whole-repo walk runs
            # it). Undeterminable (None) is conservative: proceed like the
            # pre-fix path (never skip on uncertainty). repo_root is required
            # for the reachability test — without it we cannot judge deletion,
            # so we keep the original not_owed (the reachability-gated stale
            # count already ran the same way).
            cleanup_owed = None
            if repo_root is not None:
                try:
                    cleanup_owed = count_cleanup_owed_rows(
                        project_name, repo_root=repo_root
                    )
                except Exception as exc:  # noqa: BLE001 — probe must never block
                    logger.warning(
                        "codegraph resync: cleanup-owed probe raised: %s", exc
                    )
                    cleanup_owed = None
            if not (cleanup_owed and cleanup_owed > 0):
                # v0.2.96 (M-2): a positive zero does NOT mean "nothing owed"
                # for a project with a queued truncation-exposure bump — the
                # corrupted rows are hash- AND revision-CURRENT by
                # construction (that is precisely the defect: every gate
                # skips them).  The project's owed entry overrides the
                # short-circuit; the driver's heal then decides about the
                # demote under its own freshness gate.  Soft-fail: an
                # unreadable marker state degrades to the pre-M-2 not_owed,
                # never to a wrong spawn.
                owed_bump = False
                try:
                    from vco_lib import code_embed_exposure as _exposure

                    owed_bump = _exposure.exposure_bump_owed(project_name)
                except Exception as exc:  # noqa: BLE001 — marker read never blocks
                    logger.warning(
                        "codegraph resync: exposure-marker read failed: %s", exc
                    )
                # v0.2.102 (W1-C S4/S5): the two one-time audits override
                # the short-circuit the same way, until each is recorded for
                # this project under its current key. Soft-fail: an unreadable
                # ledger reads as "owed" (both repairs are idempotent).
                audit_owed = _one_time_audits_owed(
                    project_name, analyzer, index_dot_claude,
                )
                if not owed_bump and not audit_owed:
                    return ResyncTriggerResult(
                        status="not_owed",
                        message=(
                            f"no resync owed for {project_name} — all rows at the "
                            "current embed revision"
                        ),
                    )
                if audit_owed:
                    logger.info(
                        "codegraph resync: one-time audit owed (%s) — spawning "
                        "despite zero revision-stale rows", ", ".join(audit_owed),
                    )
                logger.info(
                    "codegraph resync: truncation-exposure bump owed — "
                    "spawning despite zero revision-stale rows"
                )
            logger.info(
                "codegraph resync: %d deleted-primary row(s) owed a CG-4 "
                "sweep (embed-stale count is 0) — spawning", cleanup_owed
            )
        elif stale_counts:
            owed = {k: v for k, v in stale_counts.items() if v}
            logger.info("codegraph resync: stale rows owed: %s", owed)

    # v0.2.102 W6-B2 (review F2): serving-aware — probe the backend that
    # serves THIS graph's model (Ollama for jina / qwen3, the container for
    # CodeSage, nothing for OpenAI), so CPU-only hosts fill and resync.
    container_used = True
    if check_service:
        down, container_used = (
            code_backend_down_waiting(project_name, code_embed_url)
            if wait_for_starting_backend
            else code_backend_down(project_name, code_embed_url)
        )
        if down is not None:
            deferral = build_resync_deferral(project_name, resume_cmd, backend=down)
            return ResyncTriggerResult(
                status="deferred",
                message=f"{down} unreachable — resync deferred (see UPDATE_DEFERRED.md)",
                deferral=deferral,
            )

    # v0.2.96 (WP-3, register issue 8): a LIVE service is not a CURRENT
    # service. Liveness above only proves something answers on the port; the
    # stale population (image older than the service source — including every
    # pre-v0.2.92 image, whose /health lacks source_sha) answers fine and
    # silently truncates over-window embed input at HTTP 200. Refuse to spawn
    # the walk, hand the caller the stale-image flavour of the SAME
    # `codegraph_embed_resync_pending` entry (install.py records it exactly as
    # it records the service-down one), and say "rebuild first". This is
    # defense-in-depth around the DRIVER's gate — the authoritative verdict
    # lives in run_resync_and_verify, so the deferral auto-retry path and the
    # manual --run-resync cannot bypass it even if this arm never runs.
    # `unknown` (probe could not run, or a digest-reporting image nothing on
    # this machine can compare against) keeps the pre-gate behavior: proceed.
    # A sourceless PROJECT tree is not unknown — the verdict helper judges it
    # against the install root that owns the machine's one service.
    if check_service and container_used and code_embed_image_verdict(
        repo_root, code_embed_url,
    ) == _STALE_VERDICT:
        deferral = build_stale_image_deferral(
            project_name, _stale_image_resume_command(resume_cmd),
        )
        return ResyncTriggerResult(
            status="deferred",
            message=(
                f"code-embed service (:{DEFAULT_CODE_EMBED_PORT}) is running "
                "a STALE image — resync refused (an embed through it would "
                "silently truncate); rebuild the image first "
                "(see UPDATE_DEFERRED.md)"
            ),
            deferral=deferral,
        )

    # Build the DRIVER argv (R-7): the detached child is this module in
    # --run-resync mode. It runs the analyzer as a blocking subprocess (the
    # revision heal's scoped run over the owed files, or the whole-repo walk
    # when forced), then re-probes convergence and
    # records the one-time deferral when stale rows remain — the RT-5 walk
    # died silently precisely because nothing verified it. We do NOT pass
    # --force-recreate (that would DROP + rebuild the schema, losing all
    # rows) — the resync is purely additive re-embed of stale rows.
    #
    # We DO NOT forward --prune-stale here. CRITICAL (pre-gate correctness
    # audit C-1): the analyzer only adds a file's UUIDs to `visited_uuids`
    # when it actually WALKS the file. A revision-gated resync hash-skips
    # every already-converged file (the whole point — 90%+ of files skip),
    # so those files' rows are "unvisited" and --prune-stale would DELETE
    # them — destroying the majority of an already-converged code graph
    # (GPU-hours of vectors) while the post-walk stale-count verifier sees 0
    # stale rows (deleted rows aren't stale) and falsely reports "converged".
    # Prune is only ever safe from a FULL walk that visits every current
    # file; CG-4 orphan cleanup is handled by the F9 ignore-prune child and
    # the GUI-triggered full rebuild, NOT by this selective re-embed resync.
    # LOUD FAILURE AT THE SPAWN SEAM (v0.2.94). Everything above could still
    # decline for a legitimate reason (nothing owed, service down) — this is
    # the last gate before a REAL detached child, and the only place that
    # proves the chosen interpreter can import what that child needs. The
    # resolver accepts a venv on EXISTENCE (cheap, and matching the Rust
    # mirror); a venv that exists but is broken only shows up here.
    #
    # "started in the background" must never be printed for a child that cannot
    # import its own package — printing it anyway is precisely why the
    # 2026-09-09 defect survived two releases. Cached per interpreter per
    # process, so an 8-project "Update all" pays for one probe.
    _pf_ok, _pf_detail = _python_exe.preflight(py)
    if not _pf_ok:
        return ResyncTriggerResult(
            status="failed",
            message=(
                f"background code-graph resync NOT started for {project_name}: "
                f"{_pf_detail}. The detached analyzer would have died on import "
                f"(this is what the empty ~1 KB resync logs were). Fix the "
                f"install — `python install.py --update` from the orchestrator "
                f"root — then re-run the bundle update."
            ),
        )

    # ``-m vco_lib.codegraph_resync``, NOT ``str(Path(__file__).resolve())``
    # (v0.2.94). A FILE path makes the child's `import vco_lib` depend on its
    # cwd, and the cwd here is the USER PROJECT — so the child could only ever
    # import `vco_lib` by accident. `-m` resolves the package through the
    # interpreter's own environment, which is the thing we just preflighted.
    argv = driver_argv(
        py, Path(repo_root), analyzer, project_name,
        index_dot_claude=index_dot_claude, force_rewalk=force_rewalk,
    )

    # Detached background spawn. stdout/stderr go to a per-spawn log file
    # under <vct_root_dir>/logs/ (R-5 / RT-2 — pre-fix they went to DEVNULL,
    # so a walk that died mid-run left no record anywhere). The children
    # inherit the fd; the parent closes its handle right after spawning so
    # nothing keeps the parent's pipes open. Log-file preparation failure
    # degrades to DEVNULL (spawn must never block on logging).
    # detached_popen_kwargs: a new session on POSIX, its own windowless console
    # + process group on Windows (vco_lib.windowless_spawn).
    log_path = _resync_log_path(project_name)
    log_handle = None
    if log_path is not None:
        try:
            log_handle = open(log_path, "ab")
            _write_spawn_header(
                log_handle, project_name=project_name, python_exe=py,
                cwd=repo_root,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("codegraph resync: cannot open log file: %s", exc)
            # v0.2.94: the header write can fail on an ALREADY-OPEN handle (the
            # degrade this except exists for), and dropping the reference is not
            # closing it — the fd would leak until GC, in a function whose whole
            # discipline is that the parent owns nothing after the spawn.
            if log_handle is not None:
                try:
                    log_handle.close()
                except OSError:
                    pass
            log_handle = None
    child_out = log_handle if log_handle is not None else subprocess.DEVNULL
    from vco_lib.install_companions import detached_child_env
    from vco_lib.windowless_spawn import detached_popen_kwargs

    popen_kwargs = {
        "cwd": str(repo_root),
        "stdout": child_out,
        "stderr": child_out,
        "stdin": subprocess.DEVNULL,
        "env": detached_child_env(),  # outlives the caller: no relaunch record
        **detached_popen_kwargs(),
    }

    # v0.2.91 (#31): tell the driver WHERE its own stdout lands so it can read
    # the analyzer's end-of-walk summary lines back out of the shared log for
    # the terminal report (fd introspection is not portable; the path is).
    # Only when a real log file was opened — a DEVNULL degrade has no stats
    # source and the driver then posts a status-only terminal report.
    if log_handle is not None and log_path is not None:
        argv += ["--log-path", str(log_path)]

    # v0.2.94: the FINAL driver argv, appended to the header AFTER the
    # `--log-path` push so what is recorded is what is executed.
    if log_handle is not None:
        try:
            _write_spawn_header(log_handle, argv=argv)
        except Exception as exc:  # noqa: BLE001 — a header line never blocks a spawn
            logger.debug("codegraph resync: argv header not written: %s", exc)

    # F9: spawn the ignore-set prune as a SECOND detached child (this module
    # run as `-m`; see the __main__ handler). Background, soft-fail:
    # a prune spawn failure never blocks the resync itself. Rows it deletes
    # are regenerable derived data; the concurrent analyzer never re-writes
    # them (its walkers skip the same ignore set).
    try:
        prune_argv = [
            py, "-m", "vco_lib.codegraph_resync",
            "--prune-ignored", "--project", project_name,
            "--repo-root", str(repo_root),
        ]
        if index_dot_claude:
            prune_argv.append("--index-dot-claude")
        # Handle kept in _DETACHED_CHILDREN: suppresses the Popen destructor's
        # ResourceWarning — this child deliberately outlives the caller.
        _DETACHED_CHILDREN.append(
            subprocess.Popen(prune_argv, **popen_kwargs)  # noqa: S603 — argv is ours
        )
    except Exception as exc:  # noqa: BLE001 — prune is best-effort
        logger.warning("codegraph prune spawn failed: %s", exc)

    # v0.2.73 (M1/M3): spawn the metadata backfill as a THIRD detached child
    # (prune precedent above). data.update-only — no vectors, no embeds;
    # idempotent; a spawn failure never blocks the resync itself.
    try:
        backfill_argv = [
            py, "-m", "vco_lib.codegraph_resync",
            "--backfill-metadata", "--project", project_name,
        ]
        # Handle kept alive — see _DETACHED_CHILDREN.
        _DETACHED_CHILDREN.append(
            subprocess.Popen(backfill_argv, **popen_kwargs)  # noqa: S603 — argv is ours
        )
    except Exception as exc:  # noqa: BLE001 — backfill is best-effort
        logger.warning("codegraph metadata-backfill spawn failed: %s", exc)

    # v0.2.73 (M2) code-summary generator: NOT spawned here any more. The
    # v0.2.100 WP-13 driver (`run_resync_and_verify`) spawns it once the
    # analyzer has exited — started beside the analyzer it summarised the
    # rows the walk was about to replace (`spawn_code_summary_after_walk`).

    try:
        proc = subprocess.Popen(argv, **popen_kwargs)  # noqa: S603 — argv is ours
        # Handle kept alive — see _DETACHED_CHILDREN (the local `proc` goes
        # out of scope when this function returns; only the pid is returned).
        _DETACHED_CHILDREN.append(proc)
    except Exception as exc:  # noqa: BLE001 — spawn failure must not crash update
        # Treat a spawn failure like the service-down case: defer with a
        # re-run command so the user can complete the resync later.
        deferral = build_resync_deferral(project_name, resume_cmd)
        return ResyncTriggerResult(
            status="deferred",
            message=f"background analyze spawn failed: {exc}",
            deferral=deferral,
        )
    finally:
        # The children inherited the fd; the parent's handle is done.
        if log_handle is not None:
            try:
                log_handle.close()
            except Exception:  # noqa: BLE001
                pass

    # R-4 registration is NOT done here: the driver registers ITSELF
    # (`run_resync_and_verify`, with its own os.getpid()). `proc.pid` is not
    # the driver's pid on Windows — a venv's Scripts\python.exe is a redirector
    # that runs the real interpreter as its CHILD — so a row keyed on it was
    # never matched by the driver's progress and terminal reports and stayed
    # 'running' for good (field failure, v0.2.113 "Update all").

    log_note = f" (log: {log_path})" if log_handle is not None else ""
    return ResyncTriggerResult(
        status="launched",
        message=(
            f"background code-graph resync launched for {project_name}{log_note}"
        ),
        pid=proc.pid,
    )


def log_vectorless_degrade(
    insert_params: "dict", failure: "Exception | None", log=logger
) -> None:
    """v0.2.77 5c task 4: emit ONE audit WARNING for a code-graph object that
    degraded to vectorless (embed_revision=0) after the bounded 503 backoff
    still yielded no vector. Extracted so the analyzer's
    ``_run_deferred_embed_into`` stays a few lines (P2f ratchet).

    Best-effort: never raises (logging must not wedge a write). ``insert_params``
    is the object's insert kwargs (``properties`` holds the identity fields);
    ``failure`` is the embed exception, or None when the embedder simply
    returned no vector.
    """
    try:
        props = insert_params.get("properties") if isinstance(insert_params, dict) else None
        ident = "?"
        if isinstance(props, dict):
            ident = str(
                props.get("full_name") or props.get("name")
                or props.get("path") or props.get("file_path") or "?"
            )
        reason = (
            f"embed failed after 503 backoff ({failure})"
            if failure is not None else "embedder returned no vector"
        )
        log.warning(
            "code-graph object degraded to VECTORLESS (embed_revision=0): "
            "%s — %s; will re-embed on next walk", ident, reason,
        )
    except Exception:  # noqa: BLE001 — logging must never break the write
        pass


def union_stale_into_changed(
    source_root: "Path",
    all_files: "list[Path]",
    changed_files: "list[Path]",
    stale_set: "frozenset | set | None",
    walk_own: "tuple | None" = None,
) -> "tuple[list[Path], int]":
    """v0.2.77 5c task 5 (5c-v): add stale-revision files back into an
    incremental changed-set so ``--incremental`` can HEAL vectorless rows.

    Pure helper (no ``self``, no I/O) extracted from the analyzer so the
    monolith stays flat (P2f ratchet) and the union logic is independently
    testable. The analyzer's ``_union_stale_into_changed`` is a thin shim that
    resolves the per-run stale set and delegates here.

    THE GAP: ``_filter_changed_files`` keeps only git-diff-changed files, so a
    file whose content is UNCHANGED but which owns a stale/vectorless
    (``embed_revision`` NULL or 0) code-graph row never re-walks under
    ``--incremental`` — it never reaches ``_get_existing_module`` (where the R-1
    stale-file probe fires), so before this only a FULL walk could re-embed the
    89 vectorless rows the 5c incident wrote.

    THE FIX: any file in ``all_files`` whose path RELATIVE TO ``source_root``
    (POSIX) is in ``stale_set`` is UNIONed into ``changed_files`` even when
    git-diff didn't flag it. Rows are stored with ``path``/``file_path`` =
    ``file.relative_to(source_root).as_posix()`` (per-root relativisation), so
    testing membership with the SAME relativisation matches only rows belonging
    to THIS root (primary rows vs extra-path rows key off their own root).

    v0.2.102 R11-02: ``stale_set`` entries are ``(project_source, path)`` keys
    and ``walk_own`` is the walked root's ``(own sources, extra_root)``; only a
    stale row THIS root owns re-queues its file
    (:func:`vco_lib.codegraph_source_scope.stale_hit`) — the project's stale
    row of ``a.py`` no longer re-queues an extra folder's ``a.py``. A bare
    ``str`` entry still matches the path under any source.

    FAIL-OPEN: a ``None`` / empty ``stale_set`` → return ``(changed_files, 0)``
    unchanged (today's behaviour exactly). Never raises: a per-file relativise
    error is skipped.

    Returns ``(unioned_files, added_count)``. Order: original changed order
    preserved, newly-added stale files appended in find-order (deterministic).
    """
    if not stale_set:
        return changed_files, 0
    from vco_lib.codegraph_source_scope import stale_hit  # lazy: that module imports this one

    already = set(changed_files)
    result = list(changed_files)
    added = 0
    for f in all_files:
        if f in already:
            continue
        try:
            rel = f.relative_to(source_root).as_posix()
        except Exception:  # noqa: BLE001 — odd root: cannot key, skip
            continue
        if stale_hit(stale_set, rel, walk_own):
            result.append(f)
            already.add(f)
            added += 1
    return result, added


def _main(argv: Optional[list] = None) -> int:
    """Script entrypoint for the detached children spawned from
    :func:`spawn_background_resync`:

      * ``--prune-ignored`` — F9 ignore-set prune child.
      * ``--run-resync`` — R-7 resync DRIVER: runs the analyzer (blocking,
        no timeout), then verifies convergence and maintains the one-time
        ``codegraph_embed_resync_pending`` deferral.
    """
    import argparse

    # Script mode puts THIS file's directory (vco_lib/) on sys.path, not the
    # repo root — make `vco_lib.*` importable for the prefix resolver.
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

    parser = argparse.ArgumentParser(description="codegraph resync helpers")
    parser.add_argument("--prune-ignored", action="store_true",
                        help="delete rows whose path is in the ignore set")
    parser.add_argument("--prune-orphan-interactions", action="store_true",
                        help="delete ONLY the provably-dead unanchored "
                             "CodeInteraction rows (v0.2.105 targeted orphan "
                             "remedy — never a whole-collection stale prune)")
    parser.add_argument("--run-resync", action="store_true",
                        help="run the analyzer + verify convergence (R-7 driver)")
    parser.add_argument("--backfill-metadata", action="store_true",
                        help="data.update backfill of is_test/doc (M1/M3)")
    parser.add_argument("--project", required=True, help="project name")
    parser.add_argument("--index-dot-claude", action="store_true",
                        help="the project indexes .claude/ — do NOT prune it")
    parser.add_argument("--repo-root", help="repository root (--run-resync, --prune-ignored)")
    parser.add_argument("--analyzer", help="analyzer script path (--run-resync)")
    parser.add_argument("--prune-stale", action="store_true",
                        help="forward --prune-stale to the analyzer "
                             "(--run-resync; spawn passes it only when safe)")
    parser.add_argument("--force-rewalk", action="store_true",
                        help="forward --force-rewalk to the analyzer, bypassing "
                             "its per-file skip gate (--run-resync; set by the "
                             "extractor-generation re-index trigger)")
    parser.add_argument("--log-path",
                        help="the spawn's shared per-run log file "
                             "(--run-resync; stats source for the #31 "
                             "terminal report)")
    args = parser.parse_args(argv)

    if args.prune_ignored:
        configure_logging()
        report = prune_ignored_rows_report(
            args.project, index_dot_claude=args.index_dot_claude, repo_root=args.repo_root,
        )
        counts = report["counts"]
        total = sum(counts.values()) if counts else 0
        logger.info("codegraph prune complete: %d row(s) deleted (%s; failures=%d)",
                    total, counts, report["failures"])
        prefix = _collection_prefix(args.project)
        if args.repo_root and prefix:
            from vco_lib.codegraph_left_out import tell

            tell(args.repo_root, prefix)
        # W1-C S5: the one-time ledger entry — only for a complete, clean pass.
        if report["complete"] and not report["failures"]:
            _audits.record_audit(
                _audits.AUDIT_IGNORED_PATHS, args.project,
                ignore_set_key(args.index_dot_claude),
            )
    elif args.prune_orphan_interactions:
        configure_logging()
        from vco_lib.codegraph_source_purge import prune_orphan_interactions

        res = prune_orphan_interactions(
            args.project,
            repo_root=(Path(args.repo_root) if args.repo_root else None),
        )
        print(
            "orphan_interactions_deleted={deleted} "
            "failures={failures}{undetermined}".format(
                deleted=res["deleted"], failures=res["failures"],
                undetermined=(
                    " (scan undeterminable — nothing was deleted)"
                    if res["counted"] is None else ""),
            ),
            flush=True,
        )
        if res["counted"] is None or res["failures"]:
            return 1  # nothing deleted on unknown; partial deletes stay owed
        return 0
    elif args.run_resync:
        configure_logging()
        if not args.repo_root or not args.analyzer:
            print("[resync-driver] --run-resync needs --repo-root + --analyzer",
                  file=sys.stderr)
            return 2
        return run_resync_and_verify(
            args.project,
            Path(args.repo_root),
            Path(args.analyzer),
            prune_stale=args.prune_stale,
            force_rewalk=args.force_rewalk,
            index_dot_claude=args.index_dot_claude,
            log_path=Path(args.log_path) if args.log_path else None,
        )
    elif args.backfill_metadata:
        configure_logging()
        counts = backfill_codegraph_metadata(args.project)
        # The reserved `_file_path_*` summary keys are totals, not per-collection
        # row counts — exclude them from the updated-rows sum.
        anchored = int(counts.pop("_file_path_backfilled", 0)) if counts else 0
        unresolvable = int(counts.pop("_file_path_unresolvable", 0)) if counts else 0
        total = sum(counts.values()) if counts else 0
        logger.info("codegraph metadata backfill complete: %d row(s) updated (%s)",
                    total, counts)
        # v0.2.82 (Task 4): machine-readable anchor-backfill summary line WP-3's
        # rider (and the user) can parse from the CLI output.
        print(
            f"file_path_backfilled={anchored} unresolvable={unresolvable}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    sys.exit(_main())
