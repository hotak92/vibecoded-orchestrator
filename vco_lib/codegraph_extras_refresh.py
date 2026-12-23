# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Automatic re-index of a project's EXTRA code-graph paths (v0.2.100 W5R-04).

An extra path (launcher → project → Codegraph → "Extra codegraph paths") feeds
another checkout into the project's OWN code-graph collections. Before this
module the only thing that ever re-indexed one was the panel's manual Sync
button, so a path whose repo moved on kept serving months-old functions and
callers to every session of the project.

The trigger lives in the Stop hook (``templates/hooks/stop-codegraph-drain.
{sh,ps1}``), which spawns this module DETACHED — a Stop hook must never block
the turn. For each ENABLED extra path of the calling project it:

1. reads the path's repo ``HEAD`` and compares it with ``last_indexed_commit``
   (served by the hub in ``/config``) — the ONE staleness rule,
   :func:`extra_path_is_stale`, shared with the panel's "stale" badge;
2. when behind, or when the folder's ``.vcoignore`` is not the one its rows
   were built with, and not attempted within ``--min-interval`` seconds (per-path
   throttle, stamped BEFORE the run so a failing path is not retried every
   turn), runs the analyzer with the SAME argv the Sync button uses
   (:func:`build_extra_sync_argv`), into the project's own collection prefix,
   bounded by ``--timeout``;
3. on success records the new commit through the hub route
   ``POST /api/v1/projects/{id}/codegraph/extras/indexed`` — launcher.db keeps
   its single writer; this module never opens it. On failure (non-zero exit,
   timeout, a SOFT SKIP — the analyzer's "Code-graph analysis skipped" line,
   exit 0 with nothing indexed, judged in
   :mod:`vco_lib.codegraph_analyzer_outcome`, insert errors, a failed
   deleted-file prune) it logs and records
   NOTHING, so the path stays stale and is retried after the throttle window.
   The incremental run also removes the entities of files deleted or renamed
   away since ``last_indexed_commit`` (``vco_lib.codegraph_deleted_files``);
   the counts are in the ``done`` log line.

Every decision is one line in ``<project>/.claude/logs/codegraph_extras_refresh.log``
(size-capped). Exit status is always 0.

v0.2.102 S16-7 adds ``--list-enabled-extra-paths``: it prints the membership
list the edit-routing hooks cache under
``.claude/state/codegraph_extra_paths_cache.txt`` (refreshed on a TTL or when
launcher.db changes — never a per-edit DB read). Since v0.2.107 (CG-3) the
hooks read it only for the end-of-turn edit reminder: an edit queues nothing
for the code graph, and an extra folder is re-indexed when ITS HEAD moves
(the per-edit ``--queued`` drain is retired).

Rust counterparts (MUST MATCH, both assert
``tests/fixtures/codegraph_extra_sync_argv.json``):
``vct_launcher_core::db::codegraph_extras::{extra_path_sync_args,
extra_path_is_stale}``.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from vco_lib import codegraph_ignore_file as _ignore_file
from vco_lib import codegraph_root_lock as _root_lock
from vco_lib.codegraph_analyzer_outcome import (
    says_analysis_skipped,
    soft_skip_reason,
)
from vco_lib.codegraph_path_reconcile import (
    AnalyzerFileSnapshot,
    analyzer_file_snapshot,
    reconcile_root,
)
from vco_lib.codegraph_row_classify import root_holds_entries
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

#: Default per-path throttle between re-index ATTEMPTS (seconds).
DEFAULT_MIN_INTERVAL_SECONDS = 3600
#: Hard ceiling on one analyzer run — mirrors the launcher's
#: ``ANALYZE_TIMEOUT_SECS`` for the Sync button (30 min).
DEFAULT_TIMEOUT_SECONDS = 1800
#: Log file cap; when exceeded the older half is dropped.
LOG_MAX_BYTES = 256 * 1024
LOG_NAME = "codegraph_extras_refresh.log"


# ── The shared rules (MUST MATCH the Rust fns named in the module doc) ─────


def build_extra_sync_argv(
    path: str,
    prefix: str,
    incremental: bool,
    since_commit: Optional[str],
    primary_root: Optional[str] = None,
) -> list[str]:
    """Analyzer argv (after the script) for syncing ONE extra path.

    ``primary_root`` (the project's own folder) adds ``--primary-root``, so the
    analyzer refuses an extra path that overlaps the project (v0.2.102 W6-CGD,
    the rule in :mod:`vco_lib.codegraph_extra_overlap`).

    must match vct_launcher_core::db::codegraph_extras::extra_path_sync_args
    """
    # --as-extra-path: the analyzer's repo_path IS an extra path here, so its
    # deletes must never judge a row it cannot prove is this path's (v0.2.100).
    # --no-index-dot-claude (v0.2.111 H4): an extra never indexes its own
    # `.claude/` — explicit, so an orchestrator-clone extra is not walked
    # `.claude`-ON by the analyzer's autodetect and then swept OFF by the
    # multi-root walk / `reconcile_root` (add-then-delete churn).
    argv = [path, "--project", prefix, "--json-progress", "--as-extra-path",
            "--no-index-dot-claude"]
    if primary_root:
        argv += ["--primary-root", primary_root]
    if incremental:
        argv.append("--incremental")
        sha = (since_commit or "").strip()
        if sha:
            argv += ["--since-commit", sha]
    return argv


def nested_extra_refusal(path: str, project_root: str) -> str:
    """The refusal sentence when ``path`` overlaps the project's own folder, else "".

    A row registered before registration refused overlaps, or nested later by
    a project move, is never walked as an extra (its files are the project's,
    or excluded from it on purpose); the caller logs the sentence and skips.
    """
    from vco_lib.codegraph_extra_overlap import classify

    v = classify(path, project_root)
    return v.message if v.refused else ""


def extra_path_is_stale(head: Optional[str], last_indexed_commit: Optional[str]) -> bool:
    """True iff HEAD is known and differs from the last indexed commit.

    must match vct_launcher_core::db::codegraph_extras::extra_path_is_stale
    """
    h = (head or "").strip()
    if not h:
        return False
    last = last_indexed_commit.strip() if last_indexed_commit is not None else None
    return last != h


# ── v0.2.105 (prune lane): lost-extras detection + heal ────────────────────
#
# (The purge of REMOVED/DISABLED extra folders lives in
# vco_lib.codegraph_source_purge; refresh_extras calls it.)
#
# The pre-v0.2.105 `codegraph_orphan_interactions_pending` remedy re-walked the
# project root with `--prune-stale`, which pruned every row the walk did not
# visit — including ALL rows of every enabled extra code folder (2026-10-29
# incident: 33,464 rows deleted where 727 orphans were expected). Nothing
# re-added them: this module's commit-stamp refresh only re-indexes a path
# whose HEAD moved past `last_indexed_commit`, and the analyzer's
# unchanged-file gate skips converged files anyway. Third-party users who ran
# the printed command silently lost their extra folders' graphs the same way.
# Detection + heal below close that; the source-scoped prune and the targeted
# orphan remedy (vco_lib.codegraph_source_scope / codegraph_resync) stop new
# losses.

#: The auto_retryable condition id the detection emits (registry row in
#: ``vco_lib/deferral_conditions.toml``; retry handler ``codegraph_extras_heal``
#: in ``vco_lib/deferral_retry.py``).
MISSING_EXTRAS_CONDITION_ID = "codegraph_extra_rows_missing"


def missing_extra_paths(
    project_root: str,
    *,
    resolve: Optional[Callable[[str], object]] = None,
    count_rows: "Optional[Callable[[str, str], Optional[int]]]" = None,
) -> "Optional[list[str]]":
    """ENABLED extra paths with 0 rows of their own in the project's prefix.

    Tri-state: the list (possibly empty = positively all present), or ``None``
    when undeterminable (config unreachable, Weaviate down) — never read
    ``None`` as "none missing". A path counts as missing only when it exists,
    is not refused as nested, and HAS indexable files (the code graph's own
    walk rules, :func:`vco_lib.codegraph_parsers.scan_project`) — an empty or
    non-code folder legitimately holds no rows.
    """
    if resolve is None:
        from vco_lib import project_config

        resolve = project_config.resolve
    if count_rows is None:
        from vco_lib.codegraph_source_purge import count_rows_for_project_source

        count_rows = count_rows_for_project_source
    try:
        cfg = resolve(project_root)
    except Exception:  # noqa: BLE001 — hub down/unregistered: undeterminable
        return None
    prefix = getattr(cfg, "code_graph_collection_prefix", "") or ""
    if not prefix:
        return []
    missing: list[str] = []
    for extra in getattr(cfg, "code_graph_extra_paths", ()):
        if not getattr(extra, "enabled", False):
            continue
        path = extra.path
        if nested_extra_refusal(path, project_root):
            continue  # never walked as an extra; its rows are the project's
        try:
            p = Path(path)
            if not p.is_dir():
                continue  # unmounted/offline: the heal could not run either
        except OSError:
            continue
        n = count_rows(prefix, path)
        if n is None:
            return None  # undeterminable ⇒ no claim either way
        if n > 0:
            continue  # rows present: not missing (the common steady state —
            # one cheap aggregate, no tree walk)
        # 0 rows: confirm the folder actually has indexable files before
        # claiming a loss (the code graph's own walk rules, one home).
        try:
            from vco_lib.codegraph_parsers import scan_project

            languages, _dirs = scan_project(p)
        except Exception:  # noqa: BLE001 — unreadable tree: not provable
            continue
        if not languages:
            continue
        missing.append(path)
    return missing


def build_missing_extras_deferral(
    project_root: str, prefix: str, missing: "list[str]",
):
    """The ``codegraph_extra_rows_missing`` ledger entry (or ``None`` when
    ``DeferralEntry`` is unavailable, mirroring the resync builder). The
    printed command is a real one (a printed command is shipped code): the
    retry driver, which performs exactly this heal.
    """
    try:
        from vco_lib.deferral_report import DeferralEntry
    except Exception:  # noqa: BLE001 — broken install: no ledger write
        return None
    from vco_lib.remedy_shell import command_line

    return DeferralEntry(
        condition_id=MISSING_EXTRAS_CONDITION_ID,
        title="Extra code folder rows missing from the code graph",
        detected=(
            f"Enabled extra code folder(s) {missing} of project '{prefix}' "
            "have 0 rows of their own in the project's code-graph "
            "collections although the folders exist and contain indexable "
            "files — their rows were lost (for example by the pre-v0.2.105 "
            "orphan-cleanup command, which pruned every row a project-root "
            "walk did not visit), and no commit-diff refresh re-adds them."
        ),
        why_deferred=(
            "VCO re-indexes the folder automatically in the background (a "
            "full, non-incremental re-sync into the project's own "
            "collections); this entry clears once the folder's rows are "
            "back. To run it by hand instead, execute the command below (it "
            "is the same retry driver VCO spawns)."
        ),
        command_to_apply=command_line([
            "python", "-m", "vco_lib.deferral_retry", "--folder", project_root,
        ]),
        severity="warning",
        kg_node_refs=[],
    )


def detect_and_emit_missing_extras(project_root: str) -> "list[str]":
    """Session-start leg: detect lost extras and register the owed work.

    ONE entry per project (the missing paths ride in the ``detected`` prose).
    Soft-fail everywhere (a SessionStart hook must never break a session);
    returns the missing paths for the caller's log, ``[]`` when nothing is
    owed or nothing could be determined.
    """
    missing = missing_extra_paths(project_root)
    if not missing:
        return missing or []
    try:
        from vco_lib import project_config

        cfg = project_config.resolve(project_root)
        prefix = getattr(cfg, "code_graph_collection_prefix", "") or ""
    except Exception:  # noqa: BLE001 — detection already resolved once
        return []
    entry = build_missing_extras_deferral(project_root, prefix, missing)
    if entry is None:
        return []
    try:
        from vco_lib.deferral_emit import emit

        # Re-emitted on every session start while the heal is pending: keep
        # the first detection time (and skip an unchanged rewrite).
        emit(Path(project_root), entry, keep_first_detected=True)
    except Exception:  # noqa: BLE001 — ledger write is best-effort
        return []
    return missing


def heal_missing_extra_paths(
    project_root: str,
    analyzer: str,
    python: str,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    resolve: Optional[Callable[[str], object]] = None,
    run: "Optional[Callable[..., AnalyzerResult]]" = None,
    count_rows: "Optional[Callable[[str, str], Optional[int]]]" = None,
    record: "Optional[Callable[[str, str, str, AnalyzerResult], tuple[bool, str]]]" = None,
) -> dict[str, str]:
    """The heal the retry handler runs: a FULL, non-incremental re-sync of
    every missing extra path (the Sync-button argv —
    :func:`build_extra_sync_argv(path, prefix, False, None, project_root)`),
    under the ONE per-project walk claim. The commit is recorded on success
    like an ordinary refresh, so the staleness badge stays honest. Returns
    ``{path: outcome}``; never raises.
    """
    from vco_lib import project_config

    if resolve is None:
        resolve = project_config.resolve
    if run is None:
        run = run_analyzer
    if count_rows is None:
        from vco_lib.codegraph_source_purge import count_rows_for_project_source

        count_rows = count_rows_for_project_source
    if record is None:
        record = record_indexed
    outcomes: dict[str, str] = {}
    missing = missing_extra_paths(
        project_root, resolve=resolve, count_rows=count_rows)
    if missing is None:
        return outcomes  # undeterminable: nothing attempted (stays owed)
    try:
        cfg = resolve(project_root)
    except Exception:  # noqa: BLE001 — config went away mid-heal
        return outcomes
    prefix = getattr(cfg, "code_graph_collection_prefix", "") or ""
    project_id = getattr(cfg, "project_id", "") or ""
    if not prefix or not project_id:
        return outcomes
    from vco_lib.codegraph_walk import WalkAlreadyRunning, walk_claim

    for path in missing:
        argv = build_extra_sync_argv(path, prefix, False, None, project_root)
        try:
            with walk_claim(prefix):
                res = run(python, analyzer, argv, timeout)
        except WalkAlreadyRunning:
            outcomes[path] = "busy"
            continue
        if not res.ok:
            outcomes[path] = "analyzer_failed"
            continue
        head = git_head(path)
        if head:
            ok, _why = record(project_id, path, head, res)
            outcomes[path] = "recorded" if ok else "record_failed"
        else:
            outcomes[path] = "healed"
    # Paired clear (the child's OWN narrow clear — the retry dispatcher never
    # resolves): re-detect with the SAME deps and resolve the ledger entry
    # only on a POSITIVE empty list, never on undeterminable.
    if outcomes and not any(
            v in ("analyzer_failed", "record_failed", "busy")
            for v in outcomes.values()):
        try:
            if missing_extra_paths(
                    project_root, resolve=resolve, count_rows=count_rows) == []:
                from vco_lib.deferral_emit import resolve_conditions

                resolve_conditions(
                    Path(project_root), (MISSING_EXTRAS_CONDITION_ID,))
        except Exception:  # noqa: BLE001 — the clear never gates the heal
            pass
    return outcomes


# ── Small helpers ────────────────────────────────────────────────────────


def path_key(path: str) -> str:
    """md5 of the path string — the per-checkout lock key
    (:mod:`vco_lib.codegraph_root_lock`, the one home), so a re-index of an
    extra path serialises with any other analyzer run over the same checkout."""
    return _root_lock.path_key(path)


def git_head(path: str) -> Optional[str]:
    """``git -C <path> rev-parse HEAD`` or None (non-git / git missing)."""
    try:
        out = subprocess.run(
            ["git", "-C", path, "rev-parse", "HEAD"],
            capture_output=True, **_text_kwargs(), timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    sha = out.stdout.strip()
    return sha or None


class RunLog:
    """Append-only, size-capped, one-line-per-decision log."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __call__(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > LOG_MAX_BYTES:
                data = self.path.read_bytes()
                self.path.write_bytes(data[len(data) // 2:])
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            # v0.2.106: a log that cannot be written must not ALSO swallow the
            # reason silently — the field report had 4 failed catch-up runs and
            # a 0-byte log. Mirror the line to stderr: a manual run shows it on
            # the terminal. Under the hook stderr is redirected to that same
            # unwritable log, so there the line is still lost — the mirror
            # helps manual runs only (review C-L7).
            try:
                sys.stderr.write(line)
                sys.stderr.flush()
            except OSError:
                pass  # logging is best-effort; never fail the refresh over it


@dataclass
class AnalyzerResult:
    ok: bool
    reason: str
    files_analyzed: int = 0
    entities_indexed: int = 0
    duration_ms: int = 0
    #: v0.2.100: files deleted/renamed away since the last indexed commit, and
    #: the entities removed for them (the analyzer's deleted-file prune).
    deleted_files: int = 0
    deleted_entities: int = 0
    #: v0.2.107 (CGWRITE-11): the analyzer's walk tally line (UTC start/end,
    #: phase seconds, embeds / stamped / skipped / rows written / xref reads);
    #: "" when the run printed no final report. Followed by the files the run
    #: could not read cleanly, when there are any.
    tally: str = ""


def run_analyzer(
    python: str, analyzer: str, argv: Sequence[str], timeout: float,
) -> AnalyzerResult:
    """Run the analyzer bounded by ``timeout``; parse its ``{"final": true}``
    report line. Failure = non-zero exit, timeout, spawn error, a SOFT SKIP
    (the "Code-graph analysis skipped" line, exit 0 — nothing was indexed and
    the run must not be recorded as current; ONE home:
    :mod:`vco_lib.codegraph_analyzer_outcome`), or a final report with
    ``insert_errors`` or ``deleted_file_prune_failures`` (a partial index must
    not be recorded as current — it would never be retried; the analyzer also
    exits 5 for the latter under ``--since-commit``)."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [python, analyzer, *argv],
            capture_output=True, **_text_kwargs(), timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return AnalyzerResult(False, f"timed out after {int(timeout)}s (killed)")
    except OSError as exc:
        return AnalyzerResult(False, f"spawn failed: {exc}")
    duration_ms = int((time.monotonic() - started) * 1000)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().replace("\n", " | ")[-400:]
        return AnalyzerResult(False, f"exit {proc.returncode}: {tail or 'no stderr'}",
                              duration_ms=duration_ms)
    # v0.2.105 fix round: a SOFT SKIP exits 0 but analyzed nothing. Never let
    # it read as success — every caller records a baseline / a last-indexed
    # commit on ``ok``, and a recorded skip is never revisited (review MEDIUM).
    if (says_analysis_skipped(proc.stderr)
            or says_analysis_skipped(proc.stdout)):
        return AnalyzerResult(False, soft_skip_reason(), duration_ms=duration_ms)
    final: dict = {}
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("final") is True:
            final = obj
    if int(final.get("insert_errors", 0) or 0) > 0:
        return AnalyzerResult(False, f"{final['insert_errors']} insert error(s); partial index not recorded",
                              duration_ms=duration_ms)
    if int(final.get("deleted_file_prune_failures", 0) or 0) > 0:
        return AnalyzerResult(
            False,
            f"{final['deleted_file_prune_failures']} deleted-file prune failure(s); "
            "entities of deleted files remain, commit not recorded",
            duration_ms=duration_ms,
        )
    entities = sum(int(final.get(k, 0) or 0) for k in ("modules", "classes", "functions", "apis"))
    return AnalyzerResult(
        True, "ok", int(final.get("files_analyzed", 0) or 0), entities, duration_ms,
        deleted_files=int(final.get("deleted_files", 0) or 0),
        deleted_entities=int(final.get("deleted_file_entities", 0) or 0),
        tally="; ".join(str(final[k]) for k in ("tally", "source_problems") if final.get(k)),
    )


def record_indexed(project_id: str, path: str, commit: Optional[str], res: AnalyzerResult) -> tuple[bool, str]:
    """POST the new commit to the hub (single launcher.db writer)."""
    from vco_lib import project_config

    try:
        resp = project_config.hub_post_json(
            f"projects/{project_id}/codegraph/extras/indexed",
            {
                "path": path,
                "commit": commit,
                "files_analyzed": res.files_analyzed,
                "entities_indexed": res.entities_indexed,
                "duration_ms": res.duration_ms,
            },
        )
    except project_config.ResolverError as exc:
        return False, f"hub unreachable: {exc}"
    if resp.status_code == 200:
        return True, "recorded"
    return False, f"hub answered {resp.status_code}: {resp.text[:200]}"


# ── v0.2.102 S16-7: the membership list ────────────────────────────────────


def list_enabled_extra_paths(project_root: str, *, resolve: Optional[Callable] = None) -> list[str]:
    """Absolute paths of the project's ENABLED extra code-graph paths.

    This is the membership list the edit-routing hooks
    (``templates/hooks/_lib/route-touched-path.{sh,ps1}``) cache under
    ``.claude/state/codegraph_extra_paths_cache.txt`` for the end-of-turn edit
    reminder — they refresh the cache
    through the ``--list-enabled-extra-paths`` CLI rather than resolving per
    edit. Raises whatever the resolver raises (hub down / project
    unregistered): the caller keeps its stale cache on a failure exit.
    """
    if resolve is None:
        from vco_lib import project_config

        resolve = project_config.resolve
    cfg = resolve(project_root)
    return [e.path for e in getattr(cfg, "code_graph_extra_paths", ()) if getattr(e, "enabled", False)]


# ── The driver ───────────────────────────────────────────────────────────


@dataclass
class Deps:
    """Injection seam for tests (defaults are the real implementations)."""

    resolve: Callable[[str], object]
    git_head: Callable[[str], Optional[str]] = git_head
    run_analyzer: Callable[..., AnalyzerResult] = run_analyzer
    record: Callable[[str, str, Optional[str], AnalyzerResult], tuple[bool, str]] = record_indexed
    now: Callable[[], float] = time.time
    #: v0.2.105 (prune lane): the removed/disabled-extra purge (None → the
    #: real ``vco_lib.codegraph_source_purge.purge_rows_for_project_source``,
    #: imported lazily so this module keeps its light import surface).
    purge: "Optional[Callable[[str, str], dict]]" = None
    #: v0.2.111: analyzer-produced listing (test seam). None invokes the real
    #: analyzer's --list-files with the python/analyzer passed to refresh_extras.
    list_files: "Optional[Callable[[str], AnalyzerFileSnapshot]]" = None
    #: (prefix, root, snapshot-or-None) — one orphan sweep of an extra that is
    #: not walked this run (walks reconcile themselves). None → the real
    #: :func:`vco_lib.codegraph_path_reconcile.reconcile_root`.
    reconcile: "Optional[Callable[[str, str, Optional[AnalyzerFileSnapshot]], object]]" = None


def _non_git_stamp(state_dir: Path, path: str) -> Path:
    return state_dir / f"codegraph_extra_nongit_{path_key(path)}.json"


def _non_git_changed(state_dir: Path, path: str, fingerprint: str) -> bool:
    try:
        previous = json.loads(_non_git_stamp(state_dir, path).read_text(encoding="utf-8"))
        return previous.get("fingerprint") != fingerprint
    except (OSError, ValueError, AttributeError):
        return True


def _record_non_git_fingerprint(state_dir: Path, path: str, fingerprint: str) -> None:
    try:
        stamp = _non_git_stamp(state_dir, path)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"fingerprint": fingerprint}), encoding="utf-8")
    except OSError:
        pass


def refresh_extras(
    project_root: str,
    analyzer: str,
    python: str,
    state_dir: Path,
    log: Callable[[str], None],
    *,
    min_interval: int = DEFAULT_MIN_INTERVAL_SECONDS,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    deps: Optional[Deps] = None,
) -> dict[str, str]:
    """Check every enabled extra path of ``project_root``; re-index the stale
    ones. Returns ``{path: outcome}`` (for tests and the log). Never raises."""
    if deps is None:
        from vco_lib import project_config

        deps = Deps(resolve=project_config.resolve)
    outcomes: dict[str, str] = {}
    try:
        cfg = deps.resolve(project_root)
    except Exception as exc:  # noqa: BLE001 — hub down/unregistered: nothing to do
        log(f"skip project={project_root}: config unavailable ({exc})")
        return outcomes
    project_id = getattr(cfg, "project_id", "")
    prefix = getattr(cfg, "code_graph_collection_prefix", "")
    extras = [e for e in getattr(cfg, "code_graph_extra_paths", ()) if getattr(e, "enabled", False)]
    if not project_id or not prefix:
        log(f"skip project={project_root}: no project id / code-graph prefix")
        return outcomes

    # v0.2.105 (prune lane): rows of extra folders the hub POSITIVELY
    # reports removed or disabled are purged before the enabled loop.
    try:
        from vco_lib.codegraph_source_purge import purge_gone_extra_paths

        purge_gone_extra_paths(
            project_root, state_dir, resolve=deps.resolve,
            purge=deps.purge, log=log)
    except Exception as exc:  # noqa: BLE001 — a purge failure never blocks the refresh
        log(f"purge-gone: ERROR unexpected: {exc!r}")

    def _snapshot(path: str) -> AnalyzerFileSnapshot:
        if deps.list_files is not None:
            return deps.list_files(path)
        return analyzer_file_snapshot(python, analyzer, path)

    def _reconcile(path: str, snapshot: Optional[AnalyzerFileSnapshot]) -> None:
        """One orphan sweep of an extra that is NOT walked this run. ``None``
        = list lazily, only once the per-root daily stamp says it is due."""
        if deps.reconcile is not None:
            deps.reconcile(prefix, path, snapshot)
            return
        res = reconcile_root(
            prefix, path, analyzer=analyzer, python=python,
            state_dir=state_dir, snapshot=snapshot,
        )
        if res.outcome not in ("ok", "not_due"):
            log(f"path-reconcile: {res.line()} root={path}")

    for extra in extras:
        path = extra.path
        last = extra.last_indexed_commit
        refusal = nested_extra_refusal(path, project_root)
        if refusal:
            outcomes[path] = "overlaps_project"
            log(f"skip path={path}: {refusal}")
            continue
        head = deps.git_head(path)
        rules = _ignore_file.rules_for(path)
        if rules.problem:
            log(f"{_ignore_file.IGNORE_FILE} of path={path} is not used: {rules.problem}; "
                "the rules its rows were last built with stay in force")
        rules_changed = _ignore_file.change_pending(path, prefix)
        snapshot: Optional[AnalyzerFileSnapshot] = None
        if head is None:
            # A non-git extra has no commit diff. The analyzer's own file list
            # (path + size + mtime) is its change detector AND the reconcile's
            # current-path set; an unreadable/missing root authorises neither.
            try:
                snapshot = _snapshot(path)
            except Exception as exc:  # noqa: BLE001 — leave every row alone
                outcomes[path] = (
                    "listing_unreadable" if root_holds_entries(Path(path))
                    else "root_missing")
                log(f"path-reconcile: root/listing unavailable path={path}: {exc}")
                continue
            if not rules_changed and not _non_git_changed(state_dir, path, snapshot.fingerprint):
                outcomes[path] = "no_git_head"
                try:
                    _reconcile(path, snapshot)
                except Exception as exc:  # noqa: BLE001 — reconcile never fails refresh
                    log(f"path-reconcile: ERROR path={path}: {exc!r}")
                continue
        elif not rules_changed and not extra_path_is_stale(head, last):
            outcomes[path] = "up_to_date"
            try:
                _reconcile(path, None)
            except Exception as exc:  # noqa: BLE001 — up-to-date index stays untouched
                log(f"path-reconcile: root/listing unavailable path={path}: {exc}")
            continue
        key = path_key(path)
        stamp = state_dir / f"codegraph_extra_refresh_{key}.ts"
        try:
            last_try = float(stamp.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            last_try = 0.0
        now = deps.now()
        if last_try and now - last_try < min_interval:
            outcomes[path] = "throttled"
            continue
        lock = _root_lock.acquire(state_dir, key, log=log)
        if lock is None:
            outcomes[path] = "busy"
            log(f"busy path={path}: another analyzer run holds the lock")
            continue
        try:
            # v0.2.103: the re-index below is a FULL (or since-commit) walk of
            # the extra path under the project's OWN prefix — it goes through
            # the ONE per-project walk claim (vco_lib.codegraph_walk), so it
            # never twins a launcher/driver walk of the same project (the
            # 2026-10-14 field defect). Refusal → "busy" (same outcome shape
            # as the per-path mkdir lock above) and the throttle stamp is NOT
            # written, so the next eligible refresh retries instead of waiting
            # out min_interval for a walk that never ran. Lock ordering is
            # mkdir-lock THEN walk-claim; no holder takes them in the reverse
            # order, so no deadlock cycle exists.
            from vco_lib.codegraph_walk import WalkAlreadyRunning, walk_claim

            try:
                with walk_claim(prefix):
                    try:
                        stamp.write_text(str(int(now)), encoding="utf-8")
                    except OSError:
                        pass
                    incremental = bool(last) if head is not None else False
                    argv = build_extra_sync_argv(path, prefix, incremental, last, project_root)
                    head_label = head[:12] if head else "non-git"
                    log(f"reindex path={path} prefix={prefix} {last or 'never'}..{head_label}")
                    res = deps.run_analyzer(python, analyzer, argv, timeout)
            except WalkAlreadyRunning:
                outcomes[path] = "busy"
                log(
                    f"busy path={path} prefix={prefix}: another code-graph walk "
                    "holds the single-flight claim — not starting a twin"
                )
                continue
            if not res.ok:
                outcomes[path] = "analyzer_failed"
                log(f"FAILED path={path}: {res.reason}; last_indexed_commit unchanged")
                continue
            ok, why = deps.record(project_id, path, head, res)
            if ok and head is None and snapshot is not None:
                _record_non_git_fingerprint(state_dir, path, snapshot.fingerprint)
            outcomes[path] = "recorded" if ok else "record_failed"
            head_label = head[:12] if head else "non-git"
            log(
                f"{'done' if ok else 'NOT RECORDED'} path={path} commit={head_label} "
                f"files={res.files_analyzed} entities={res.entities_indexed} "
                f"deleted_files={res.deleted_files} removed_entities={res.deleted_entities} "
                f"ms={res.duration_ms} {res.tally}: {why}"
            )
        finally:
            _root_lock.release(lock)
    return outcomes


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m vco_lib.codegraph_extras_refresh")
    ap.add_argument("--project-root", required=True)
    # Optional only because --list-enabled-extra-paths never runs the analyzer;
    # the refresh validates its presence below.
    ap.add_argument("--analyzer", default=None)
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--min-interval", type=int, default=None)
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    ap.add_argument(
        "--list-enabled-extra-paths", action="store_true",
        help="print the project's ENABLED extra paths (one per line) for the "
             "routing hooks' membership cache, then exit; exits 3 when the "
             "config cannot be resolved so the caller keeps its stale cache",
    )
    args = ap.parse_args(argv)

    root = Path(args.project_root)

    if args.list_enabled_extra_paths:
        try:
            for p in list_enabled_extra_paths(str(root)):
                print(p)
        except Exception as exc:  # noqa: BLE001 — caller keeps its stale cache
            print(f"list-enabled-extra-paths: config unavailable: {exc}", file=sys.stderr)
            return 3
        return 0

    if not args.analyzer:
        ap.error("--analyzer is required unless --list-enabled-extra-paths is given")

    state_dir = Path(args.state_dir) if args.state_dir else root / ".claude" / "state"
    log = RunLog(root / ".claude" / "logs" / LOG_NAME)
    min_interval = args.min_interval
    if min_interval is None:
        raw = os.environ.get("VCO_CODEGRAPH_EXTRAS_MIN_INTERVAL_SECONDS", "")
        min_interval = int(raw) if raw.isdigit() else DEFAULT_MIN_INTERVAL_SECONDS
    try:
        refresh_extras(
            str(root), args.analyzer, sys.executable, state_dir, log,
            min_interval=min_interval, timeout=args.timeout,
        )
    except Exception as exc:  # noqa: BLE001 — detached child: log, never raise
        log(f"ERROR unexpected: {exc!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
