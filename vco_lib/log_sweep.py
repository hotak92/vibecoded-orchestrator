# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Prune the logs and leftovers VCO itself writes (v0.2.113, A-043).

``<vct_root>/logs`` took one file per kg-sync, resync and deferral retry and
nothing ever removed one: a two-month-old install held 20 653 files. This
module is the ONE home of what gets removed and trimmed there. It runs beside
the scratch sweep (``python -m vco_lib.scratch_dir sweep --logs``), DETACHED
from the SessionStart hook ``session-start-kg-loader``, so even the first run
over 20 000 files never holds a session start.

What it does:

* **Per-run logs** (:data:`RUN_LOGS`, :data:`HARDWARE_RECONFIG_LOG`) untouched
  for the TTL are deleted. Only a name one of VCO's own writers produces
  matches: a log a user or an agent parked in the same directory is never
  touched. A file some process still holds open, one whose name carries a
  LIVE pid, and one a live record names (:func:`recorded_log_names`: the
  machine's state files, the pending actions of every registered project) are
  kept.
* **Append-only ledgers** (the ``*_LEDGERS`` tables) nothing else trims are
  cut to their last lines by :func:`vco_lib.atomic.rotate_tail_lines`.
* **Orphan temp files** of killed atomic writers, a day old
  (:func:`vco_lib.atomic.sweep_state_dir`, which proves ownership first).
* **Wait-guard state** of chats idle for longer than its longest window
  (:func:`vco_lib.wait_guard.sweep_state`).

The machine-wide part runs at most once per :data:`MACHINE_INTERVAL_S` across
every project and session, and stops after :data:`RUN_BUDGET_S`; a run that
stopped early gives its claim back, so the next session start continues.

``VCO_LOG_TTL_HOURS`` (default 336 = 14 days, the retention the launcher and
hub logs already have; ``0`` = delete no log, trim no ledger) is read from the
environment, then from ``<orchestrator root>/.claude/env``: the logs belong to
the machine, not to one project.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

TTL_ENV = "VCO_LOG_TTL_HOURS"
DEFAULT_TTL_HOURS = 14 * 24

#: The machine-wide part runs at most this often.
MACHINE_INTERVAL_S = 6 * 3600.0
CLAIM_REL = ("state", "log-sweep.claim")

#: Longest the per-run-log deletion works in one run.
RUN_BUDGET_S = 60.0

#: A temp file of a killed writer is an orphan after a day.
ORPHAN_TMP_AGE_S = 24 * 3600.0

#: ``(directory under <vct_root>, name shape)`` of every per-run / per-day log.
#: The optional ``pid`` group is the writer's process id. Writers:
#: ``templates/scripts/sync_knowledge_graph.py::_details_log_path``;
#: ``vco_lib/child_process.py::_open_log`` (the two stems install.py passes);
#: the deferral-retry driver up to v0.2.106 (its files stay behind);
#: ``vco_lib/codegraph_resync.py::_resync_log_path`` (random part since
#: v0.2.113; no ns/pid before
#: v0.2.105); ``vco_lib/owed_work.py`` (worker and per-job);
#: ``claude_mcp_servers/weaviate_mcp/query_logger.py`` (one per day).
RUN_LOGS: tuple[tuple[tuple[str, ...], re.Pattern[str]], ...] = (
    (("logs",), re.compile(r"(?:kg-sync|shared-kg-seed)-\d{8}T\d{6}(?:-\d{6})?Z\.log")),
    (("logs",), re.compile(r"deferral-retry-\d{8}-\d{6}\.log")),
    (("logs",), re.compile(r"resync-[A-Za-z0-9_.-]+-\d{8}-\d{6}(?:-\d{9}-(?P<pid>\d+)(?:-[0-9a-f]{6})?)?\.log")),
    (("logs",), re.compile(r"owed-work-worker-\d{8}-\d{6}-(?P<pid>\d+)\.log")),
    (("logs",), re.compile(r"owed-work-(?!worker-).+-(?P<pid>\d+)-\d{8}-\d{6}\.log")),
    (("logs", "weaviate_mcp"),
     re.compile(r"\d{4}-\d{2}-\d{2}_(?:queries|tool_usage)\.jsonl")),
)

#: The launcher's hardware-change runs, in ``<orchestrator root>/state/logs``
#: (``launcher/src-tauri/src/commands/installer.rs``).
HARDWARE_RECONFIG_LOG = re.compile(r"hardware-reconfig-[0-9TZ_.-]+\.log")

_MIB = 1024 * 1024


@dataclass(frozen=True)
class Ledger:
    """An append-only file no writer trims. ``held_open``: a process may keep
    it open in append mode, so it is trimmed in place (same inode)."""

    rel: str
    max_bytes: int
    keep_lines: int
    held_open: bool = False


#: Under ``<vct_root>``. Not listed because their writer already bounds them:
#: gateway-usage, kg_update_tokens, rl_telemetry_loss, hook_timing,
#: resolver_warn, engine-start, model-gateway.boot, detached-children,
#: local-models-native, launcher.<date>, hub.<date>.
MACHINE_LEDGERS: tuple[Ledger, ...] = (
    Ledger("metrics/query_enrichment.jsonl", 8 * _MIB, 20_000),
    Ledger("metrics/embedding_failures.jsonl", 4 * _MIB, 4_000),
    Ledger("metrics/failures.jsonl", 4 * _MIB, 5_000),
    Ledger("metrics/compactions.jsonl", 2 * _MIB, 5_000),
    Ledger("metrics/kg_sync_failures.jsonl", 1 * _MIB, 1_000),
    Ledger("metrics/bundled_versions.jsonl", 1 * _MIB, 1_000),
    Ledger("metrics/claude_api_runs.jsonl", 8 * _MIB, 10_000),
    Ledger("metrics/post-tool-use-async.log", 1 * _MIB, 2_000, held_open=True),
    Ledger("cache/dropped_writes.jsonl", 1 * _MIB, 1_000),
    Ledger("cache/access_check_warn.jsonl", 1 * _MIB, 1_000),
    Ledger("cache/weaviate_class_check.jsonl", 2 * _MIB, 200),
    Ledger("logs/model-gateway.log", 20 * _MIB, 50_000, held_open=True),
    Ledger("logs/hub-revive.log", 1 * _MIB, 2_000),
    Ledger("logs/codegraph-parsers.log", 1 * _MIB, 2_000),
    Ledger("logs/local-models-health.log", 1 * _MIB, 2_000),
    Ledger("logs/vct-hub.launchd.out", 1 * _MIB, 2_000, held_open=True),
    Ledger("logs/vct-hub.launchd.err", 1 * _MIB, 2_000, held_open=True),
    Ledger("launcher_errors.jsonl", 2 * _MIB, 5_000),
    Ledger("services-watcher.jsonl", 2 * _MIB, 5_000),
)

#: Under ``<orchestrator root>/state/logs``. ``install.jsonl`` keeps many runs
#: (a run writes a few hundred lines; the resume loader needs the last one).
ROOT_LEDGERS: tuple[Ledger, ...] = (
    Ledger("install.jsonl", 8 * _MIB, 20_000),
    Ledger("launcher_errors.jsonl", 2 * _MIB, 5_000),
    Ledger("services-watcher.jsonl", 2 * _MIB, 5_000),
)

#: Under ``<project>/.claude/logs``.
PROJECT_LEDGERS: tuple[Ledger, ...] = (
    Ledger("config_changes.jsonl", 4 * _MIB, 5_000),
    Ledger("worktree-guard.jsonl", 4 * _MIB, 5_000),
    Ledger("subagent-reconciliation.jsonl", 4 * _MIB, 5_000),
    Ledger("subagent-reconcile-files.jsonl", 4 * _MIB, 5_000),
    Ledger("security_events.jsonl", 4 * _MIB, 10_000),
    Ledger("credential_alerts.jsonl", 4 * _MIB, 10_000),
    Ledger("auto-resolutions.jsonl", 4 * _MIB, 10_000),
    Ledger("container_port_check.jsonl", 2 * _MIB, 5_000),
    Ledger("kg-commit-reviews.jsonl", 2 * _MIB, 5_000),
    Ledger("kg-commit-review.log", 2 * _MIB, 5_000, held_open=True),
    Ledger("kg-summary-generator.log", 2 * _MIB, 5_000, held_open=True),
    Ledger("code-summary-generator.log", 2 * _MIB, 5_000, held_open=True),
)

#: ``<vct_root>`` directories an atomic writer leaves temp files in.
TMP_DIRS: tuple[str, ...] = ("", "metrics", "state", "cache", "model-gateway")

#: Records larger than this are not scanned for log names.
_RECORD_MAX_BYTES = 1 * _MIB
_LOG_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+\.(?:log|jsonl)")


@dataclass
class LogSweepResult:
    removed: int = 0
    trimmed: list[str] = field(default_factory=list)
    temps: int = 0
    wait_guard: int = 0
    #: ``{path: reason}`` for every file that could not be removed.
    errors: dict[str, str] = field(default_factory=dict)
    #: False when the machine part was not this run's to do (another session
    #: did it within :data:`MACHINE_INTERVAL_S`).
    machine: bool = False
    #: True when :data:`RUN_BUDGET_S` ended the run with logs left to check.
    partial: bool = False


def _orchestrator_root() -> Path:
    return Path(__file__).resolve().parents[1]


def resolve_ttl_hours(root: Optional[Path] = None) -> int:
    """The log TTL in hours (see the module docstring for where it is read)."""
    from vco_lib.scratch_dir import claude_env_value, parse_ttl  # noqa: PLC0415

    raw = os.environ.get(TTL_ENV)
    if raw is None:
        raw = claude_env_value(root or _orchestrator_root(), TTL_ENV)
    return parse_ttl(raw, DEFAULT_TTL_HOURS)


def open_files_under(directory: Path) -> Optional[set[str]]:
    """Real paths under *directory* some process of this user holds open, or
    ``None`` when that cannot be told. Empty on Windows, where the delete of a
    file a VCO writer holds open is refused by the system itself."""
    if os.name == "nt":
        return set()
    prefix = os.path.realpath(directory) + os.sep
    found: set[str] = set()
    if os.path.isdir("/proc/self/fd"):
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                fds = os.listdir(f"/proc/{pid}/fd")
            except OSError:
                continue  # ended, or another user's
            for fd in fds:
                try:
                    target = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if target.startswith(prefix):
                    found.add(target)
        return found
    from vco_lib.console_text import subprocess_text_kwargs  # noqa: PLC0415

    try:  # macOS: lsof ships with the system
        proc = subprocess.run(["lsof", "-u", str(os.getuid()), "-Fn"], capture_output=True,
                              timeout=120, check=False, **subprocess_text_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    if not proc.stdout:
        return None
    return {line[1:] for line in proc.stdout.splitlines() if line.startswith("n" + prefix)}


def recorded_log_names(vct_root: Path, folders: Iterable[Path]) -> set[str]:
    """Names of log files a live record mentions: the machine's state files
    and the pending-actions ledger of each of *folders*."""
    records = [folder / ".claude" / "context" / "UPDATE_DEFERRED.md" for folder in folders]
    for dirpath, _dirs, files in os.walk(vct_root / "state"):
        records.extend(Path(dirpath, name) for name in files)
    names: set[str] = set()
    for record in records:
        try:
            if record.stat().st_size > _RECORD_MAX_BYTES:
                continue
            names.update(_LOG_NAME_RE.findall(record.read_text("utf-8", errors="replace")))
        except OSError:
            continue
    return names


def registered_folders(vct_root: Path) -> Optional[set[Path]]:
    """The folder of every project the launcher knows; empty without a
    launcher database, ``None`` when there is one that cannot be read."""
    from vco_lib.project_move import registered_projects_or_none  # noqa: PLC0415

    db = vct_root / "launcher.db"
    if not db.exists():
        return set()
    rows = registered_projects_or_none(db)
    return None if rows is None else {Path(r["folder_path"]) for r in rows if r["folder_path"]}


def _expired(directory: Path, shapes: list[re.Pattern[str]],
             cutoff: float) -> list[tuple[str, Optional[int]]]:
    """``(path, writer pid)`` of the regular files of these shapes last
    written before *cutoff*."""
    out: list[tuple[str, Optional[int]]] = []
    try:
        entries = os.scandir(directory)
    except OSError:
        return out
    with entries:
        for entry in entries:
            match = next((m for m in (s.fullmatch(entry.name) for s in shapes) if m), None)
            if match is None:
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                    continue
            except OSError:
                continue
            pid = match.groupdict().get("pid")
            out.append((entry.path, int(pid) if pid else None))
    return out


def prune_run_logs(
    vct_root: Path, root: Path, *, cutoff: float, keep_names: set[str],
    result: LogSweepResult, budget_s: float = RUN_BUDGET_S,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Delete the per-run logs last written before *cutoff* into *result*."""
    from vco_lib.update_lock import pid_alive  # noqa: PLC0415

    shapes: dict[Path, list[re.Pattern[str]]] = {}
    for rel, shape in RUN_LOGS:
        shapes.setdefault(vct_root.joinpath(*rel), []).append(shape)
    shapes[root / "state" / "logs"] = [HARDWARE_RECONFIG_LOG]
    deadline = clock() + budget_s
    for directory, patterns in shapes.items():
        doomed = _expired(directory, patterns, cutoff)
        if not doomed:
            continue
        in_use = open_files_under(directory)
        if in_use is None:
            result.errors[str(directory)] = "cannot tell which logs are open - none deleted"
            continue
        real_dir = os.path.realpath(directory)
        for path, pid in doomed:
            if clock() > deadline:
                result.partial = True
                return
            name = os.path.basename(path)
            if name in keep_names or os.path.join(real_dir, name) in in_use:
                continue
            if pid is not None and pid_alive(pid) is not False:
                continue
            try:
                os.unlink(path)
                result.removed += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                result.errors[path] = str(exc)


def trim_ledgers(base: Path, ledgers: Iterable[Ledger], result: LogSweepResult) -> None:
    """Cut each oversized ledger to its last lines."""
    from vco_lib.atomic import rotate_tail_lines  # noqa: PLC0415

    for ledger in ledgers:
        path = base / ledger.rel
        if path.is_symlink():
            continue
        if rotate_tail_lines(path, max_bytes=ledger.max_bytes, keep_lines=ledger.keep_lines,
                             in_place=ledger.held_open):
            result.trimmed.append(str(path))


def _sweep_temps(vct_root: Path, result: LogSweepResult) -> None:
    from vco_lib.atomic import sweep_stale_tmp, sweep_state_dir  # noqa: PLC0415

    for rel in TMP_DIRS:
        result.temps += len(sweep_state_dir(vct_root / rel, max_age_s=ORPHAN_TMP_AGE_S))
    # kg-update-nudge.{sh,ps1} stage their counter as `.kg_update_tokens.<8 chars>`.
    result.temps += len(sweep_stale_tmp(
        vct_root / "metrics" / "kg_update_tokens.jsonl", tmp_prefix=".kg_update_tokens.",
        suffix="", max_age_s=ORPHAN_TMP_AGE_S))


def session_sweep(project: Path, *, vct_root: Optional[Path] = None,
                  root: Optional[Path] = None, now: Optional[float] = None) -> LogSweepResult:
    """Everything one session start owes: this project's ledgers, and the
    machine part when no other session did it recently."""
    from vco_lib.atomic import claim_once  # noqa: PLC0415
    from vco_lib.paths import vct_root_dir  # noqa: PLC0415
    from vco_lib.wait_guard import sweep_state  # noqa: PLC0415

    vct_root = Path(vct_root) if vct_root is not None else vct_root_dir()
    root = Path(root) if root is not None else _orchestrator_root()
    stamp = time.time() if now is None else now
    ttl = resolve_ttl_hours(root)
    result = LogSweepResult()
    if ttl > 0:
        trim_ledgers(Path(project) / ".claude" / "logs", PROJECT_LEDGERS, result)
    claim = vct_root.joinpath(*CLAIM_REL)
    if not vct_root.is_dir() or claim_once(claim, stale_after_s=MACHINE_INTERVAL_S) is not True:
        return result
    result.machine = True
    _sweep_temps(vct_root, result)
    result.wait_guard = sweep_state(vct_root / "wait_guard", now=stamp)
    if ttl > 0:
        trim_ledgers(vct_root, MACHINE_LEDGERS, result)
        trim_ledgers(root / "state" / "logs", ROOT_LEDGERS, result)
        folders = registered_folders(vct_root)
        if folders is None:
            result.errors[str(vct_root / "launcher.db")] = (
                "cannot tell which logs the projects' pending actions name - none deleted")
        else:
            prune_run_logs(vct_root, root, cutoff=stamp - ttl * 3600.0,
                           keep_names=recorded_log_names(vct_root, {Path(project), root, *folders}),
                           result=result)
    if result.partial:
        try:
            claim.unlink()
        except OSError as exc:
            print(f"log_sweep: cannot release {claim}: {exc}", file=sys.stderr)
    return result
