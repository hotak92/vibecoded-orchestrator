# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Where a DETACHED code-graph walk is: one small file, relayed to the hub.

A walk the launcher runs itself streams the analyzer's ``--json-progress``
lines through a pipe. A detached walk (install resync, owed-work worker) has
no such pipe: its driver ran the analyzer with its output going to a log, and
told the hub only "started" and "finished" — so the launcher showed
"building code graph…" with no count for a walk that can take over an hour.

The channel, all of it best-effort (a failure here never fails a walk):

1. the driver sets :data:`PROGRESS_FILE_ENV` for the analyzer; the analyzer's
   per-file progress emitter (:func:`build_emitter` — the ``--json-progress``
   stdout lines live here too, so the analyzer holds one call) then also
   writes :func:`progress_path`'s file —
   ``{seen, total, file, lang, phase, message, pid, at}`` — atomically, at
   most every :data:`WRITE_INTERVAL_S` (a stage change is written at once);
2. while the analyzer runs, the driver's :class:`HubRelay` thread reads that
   file every :data:`RELAY_INTERVAL_S` and POSTs what changed to the hub
   (``…/codegraph-builds/progress``), which stores it in the project's
   ``code_graph_builds`` row; the launcher reads the row;
3. the owed-work queue status (``vco_lib.owed_work.status``) reads the same
   file for the project its worker is running.

An ENV VAR rather than an analyzer flag on purpose: the driver runs the
project's own copy of the analyzer, and a copy older than this channel must
keep walking (it ignores the variable) instead of refusing an unknown flag.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

#: Set by the driver for the analyzer child: the file to keep current.
PROGRESS_FILE_ENV = "VCO_CODEGRAPH_PROGRESS_FILE"
#: Under the walked project: git-excluded with the rest of ``.claude/state``
#: and transient to the code graph itself.
PROGRESS_REL = Path(".claude") / "state" / "codegraph-walk-progress.json"
#: Seconds between two writes of the file while files tick by.
WRITE_INTERVAL_S = 2.0
#: Seconds between two relays to the hub.
RELAY_INTERVAL_S = 15.0
#: A file not rewritten for this long describes a walk that is gone (or one
#: stuck on a single file for 30 minutes — then its numbers are still true,
#: but nothing reads them as live).
STALE_AFTER_S = 1800.0
#: Hub answers after which the relay stops asking for this walk: 404 = a hub
#: older than the route (or a project it does not know), 409 = the project's
#: row is not this driver's running walk (the driver was never registered, or
#: another walk superseded it).
GIVE_UP_HTTP_CODES = (404, 409)
#: Line 2 is one display line.
DETAIL_MAX_CHARS = 200
#: ``phase`` of the one progress line emitted after the last file, when the
#: cross-reference pass starts. The launcher shows it as the walk's phase.
# must match launcher/src-tauri/vct-launcher-core/src/analyzer_progress.rs (PHASE_CROSS_REFERENCES)
PHASE_CROSS_REFERENCES = "cross-references"
#: The highest fraction a stage line may carry: a stage is never "complete".
STAGE_FRACTION_MAX = 0.99
#: What the analyzer says while that stage runs (line 2).
STAGE_MESSAGES = {PHASE_CROSS_REFERENCES: "Linking cross-references"}


def json_progress_payload(frac: Any, msg: str, fpath: str, lang: str, *,
                          seen: Optional[int] = None, total: Optional[int] = None,
                          phase: Optional[str] = None) -> Dict[str, Any]:
    """One ``--json-progress`` line of the analyzer as a dict: ``progress``
    (bounded to [0, 1], so float drift cannot push a bar past the end),
    ``message``, ``file``, ``lang``; plus ``seen`` / ``total`` — the REAL file
    counters a reader draws "n / N files" and a bar from — only when the
    caller has both and the total is positive, and ``phase`` only when the
    line names a stage rather than a file.

    Read by ``launcher/src-tauri/vct-launcher-core/src/analyzer_progress.rs``.
    """
    try:
        frac_f = float(frac)
    except Exception:  # noqa: BLE001 — a garbage fraction is 0, never a crash
        frac_f = 0.0
    frac_f = min(1.0, max(0.0, frac_f))
    payload: Dict[str, Any] = {"progress": frac_f, "message": msg, "file": fpath, "lang": lang}
    try:
        if seen is not None and total is not None and int(total) > 0:
            seen_i, total_i = int(seen), int(total)  # both, or neither
            payload["seen"] = max(0, seen_i)
            payload["total"] = total_i
    except (TypeError, ValueError):
        pass
    if phase:
        payload["phase"] = str(phase)
    return payload


def stdout_emitter(out: Any = None) -> Callable[..., None]:
    """The analyzer's ``--json-progress`` emitter: one JSON line per call on
    stdout, flushed so the parent's line reader sees each file as it starts."""

    def emit(frac: Any, msg: str, fpath: str, lang: str, *, seen: Any = None,
             total: Any = None, phase: Optional[str] = None) -> None:
        print(json.dumps(json_progress_payload(
            frac, msg, fpath, lang, seen=seen, total=total, phase=phase)),
            file=out, flush=True)

    return emit


class _RememberingEmitter:
    """An emitter that remembers the fraction of the last per-file tick, so
    the stage that follows the files (:func:`emit_stage`) can keep the bar
    where the files left it instead of claiming the walk is complete."""

    def __init__(self, emit: Callable[..., None]) -> None:
        self._emit = emit
        self.last_fraction: Optional[float] = None

    def __call__(self, frac: Any, msg: str, fpath: str, lang: str, **counters: Any) -> None:
        if not counters.get("phase"):
            try:
                self.last_fraction = min(1.0, max(0.0, float(frac)))
            except Exception:  # noqa: BLE001 — a garbage fraction is not remembered
                pass
        self._emit(frac, msg, fpath, lang, **counters)


def build_emitter(*, json_progress: bool, environ: Optional[Dict[str, str]] = None,
                  out: Any = None) -> Optional[Callable[..., None]]:
    """The analyzer's per-file progress emitter: the stdout JSON lines when
    ``json_progress``, the walk-progress file when the driver named one
    (:data:`PROGRESS_FILE_ENV`), both, or ``None`` when neither is asked.
    A failing file write never reaches the analysis; the stdout emitter keeps
    its own behaviour (the analyzer already guards every call)."""
    to_stdout = stdout_emitter(out) if json_progress else None
    to_file = emitter_from_env(environ)
    if to_file is None:
        return _RememberingEmitter(to_stdout) if to_stdout is not None else None

    def emit(frac: Any, msg: str, fpath: str, lang: str, **counters: Any) -> None:
        try:
            to_file(frac, msg, fpath, lang, **counters)
        except Exception:  # noqa: BLE001 — observability only
            pass
        if to_stdout is not None:
            to_stdout(frac, msg, fpath, lang, **counters)

    return _RememberingEmitter(emit)


def stage_fraction(emitter: Any) -> float:
    """The fraction a stage line carries: where the last per-file tick left
    the walk (``0.0`` when no file was reported), and never ``1.0`` — the
    walk is not complete while a stage is still running, and a reader that
    draws the fraction must not show a full bar for it. ``1.0`` belongs to
    the analyzer's closing line alone."""
    last = getattr(emitter, "last_fraction", None)
    if not isinstance(last, (int, float)):
        return 0.0
    return min(float(last), STAGE_FRACTION_MAX)


def emit_stage(emitter: Optional[Callable[..., None]], phase: str) -> None:
    """Tell ``emitter`` (when there is one) that the walk entered ``phase`` —
    a stage with no per-file tick. The line keeps the files' last fraction
    (:func:`stage_fraction`); readers that know ``phase`` show the stage and
    no bar. Never raises."""
    if emitter is None:
        return
    try:
        emitter(stage_fraction(emitter), STAGE_MESSAGES.get(phase, phase), "", "", phase=phase)
    except Exception:  # noqa: BLE001 — progress never blocks the analysis
        pass


def progress_path(repo_root: "Path | str") -> Path:
    """The progress file of a walk of ``repo_root``."""
    return Path(repo_root) / PROGRESS_REL


def progress_payload(seen: Any, total: Any, *, file: str = "", lang: str = "",
                     phase: Optional[str] = None, message: str = "",
                     pid: Optional[int] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """The file's content. ``seen`` / ``total`` are the analyzer's own counters
    (files finished / files dispatched); without a positive total neither is
    written — a reader never gets a total nobody counted."""
    out: Dict[str, Any] = {"at": float(time.time() if now is None else now)}
    try:
        if seen is not None and total is not None and int(total) > 0:
            seen_i, total_i = int(seen), int(total)  # both, or neither
            out["total"] = total_i
            out["seen"] = max(0, min(seen_i, total_i))
    except (TypeError, ValueError):
        pass
    if file:
        out["file"] = str(file)
    if lang:
        out["lang"] = str(lang)
    if phase:
        out["phase"] = str(phase)
    if message:
        out["message"] = " ".join(str(message).split())[:DETAIL_MAX_CHARS]
    if pid is not None:
        out["pid"] = int(pid)
    return out


def write_progress(path: "Path | str", payload: Dict[str, Any]) -> bool:
    """Replace ``path`` with ``payload`` atomically (a reader never sees half
    a document). False — and nothing raised — when it could not be written."""
    target = Path(path)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, target)
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def read_progress(path: "Path | str", *, max_age_s: Optional[float] = STALE_AFTER_S,
                  now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The file's content, or ``None`` when it is absent, unreadable, not a
    JSON object, or older than ``max_age_s`` (``None`` = any age)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    at = data.get("at")
    if not isinstance(at, (int, float)):
        return None
    if max_age_s is not None and (time.time() if now is None else now) - float(at) > max_age_s:
        return None
    return data


def clear_progress(path: "Path | str") -> None:
    """Remove the file (the walk ended). Never raises."""
    try:
        Path(path).unlink()
    except OSError:
        pass


def describe(data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """``{line1, line2, done, total}`` for a progress document — the two lines
    a reader with no launcher at hand (the owed-work status) shows. ``done`` /
    ``total`` are present only with a real total. ``None`` for no document.

    The launcher builds the same lines for the same counters in
    ``vct_launcher_core::analyzer_progress::WalkProgress``.
    """
    if not data:
        return None
    total = data.get("total")
    seen = data.get("seen")
    has_counter = isinstance(total, int) and total > 0 and isinstance(seen, int)
    phase = data.get("phase")
    if phase == PHASE_CROSS_REFERENCES:
        line1 = "code graph: linking cross-references"
    elif phase:
        line1 = f"code graph: {phase}"
    elif has_counter:
        line1 = f"code graph: {seen:,} / {total:,} files"
    else:
        line1 = "code graph: analysing files"
    out: Dict[str, Any] = {"line1": line1, "line2": data.get("message") or None}
    if has_counter and not phase:
        out["done"] = seen
        out["total"] = total
    return out


class ThrottledWriter:
    """The analyzer's emitter for :data:`PROGRESS_FILE_ENV`: called once per
    file (thousands of times), it writes the file at most every
    ``interval_s`` — and at once when the stage changes, so the stage after
    the last file is never lost to the throttle."""

    def __init__(self, path: "Path | str", *, interval_s: float = WRITE_INTERVAL_S,
                 clock: Callable[[], float] = time.monotonic,
                 pid: Optional[int] = None) -> None:
        self.path = Path(path)
        self.interval_s = interval_s
        self._clock = clock
        self._pid = os.getpid() if pid is None else pid
        self._last_write: Optional[float] = None
        self._last_phase: Optional[str] = None
        self._seen: Any = None
        self._total: Any = None

    def __call__(self, frac: Any, msg: str, fpath: str, lang: str, *,
                 seen: Any = None, total: Any = None, phase: Optional[str] = None) -> None:
        # A stage line carries no counters of its own: keep the walk's last.
        if seen is not None and total is not None:
            self._seen, self._total = seen, total
        elif phase and self._total is not None:
            self._seen = self._total
        now = self._clock()
        due = self._last_write is None or now - self._last_write >= self.interval_s
        if not due and phase == self._last_phase:
            return
        if write_progress(self.path, progress_payload(
                self._seen, self._total, file=fpath, lang=lang, phase=phase,
                message=msg, pid=self._pid)):
            self._last_write = now
            self._last_phase = phase


def emitter_from_env(environ: Optional[Dict[str, str]] = None) -> Optional[ThrottledWriter]:
    """The analyzer's file emitter when its driver asked for one, else ``None``."""
    raw = ((environ if environ is not None else os.environ).get(PROGRESS_FILE_ENV) or "").strip()
    return ThrottledWriter(raw) if raw else None


def hub_payload(data: Dict[str, Any], *, pid: int, repo_root: "Path | str | None") -> Optional[Dict[str, Any]]:
    """The body of the hub's ``…/codegraph-builds/progress`` POST for a
    progress document, or ``None`` when the document has no real counter yet
    (nothing worth a request). ``pid`` is the DRIVER's — the one the row was
    registered with."""
    total = data.get("total")
    seen = data.get("seen")
    if not (isinstance(total, int) and total > 0 and isinstance(seen, int)):
        return None
    body: Dict[str, Any] = {"pid": int(pid), "files_seen": seen, "files_total": total}
    detail = data.get("message")
    if detail:
        body["detail"] = str(detail)[:DETAIL_MAX_CHARS]
    if data.get("phase"):
        body["phase"] = str(data["phase"])
    if repo_root:
        body["repo_root"] = str(repo_root)
    return body


class HubRelay:
    """Relays a walk's progress file to the hub while the analyzer runs.

    ``post(payload)`` is the wire call (``codegraph_resync`` passes its one
    hub helper bound to the ``/progress`` subpath). It may raise: every
    failure is swallowed, and a hub that answers one of
    :data:`GIVE_UP_HTTP_CODES` is not asked again. Use as a context manager around the analyzer run::

        with HubRelay(path, post=..., pid=os.getpid(), repo_root=root):
            subprocess.run(argv)
    """

    def __init__(self, path: "Path | str", *, post: Callable[[Dict[str, Any]], Any],
                 pid: int, repo_root: "Path | str | None" = None,
                 interval_s: float = RELAY_INTERVAL_S) -> None:
        self.path = Path(path)
        self._post = post
        self._pid = pid
        self._repo_root = repo_root
        self._interval_s = interval_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_sent: Optional[Dict[str, Any]] = None
        self._gave_up = False
        self.sent = 0

    def relay_once(self) -> bool:
        """Read the file and POST it when it changed. True when a POST went out."""
        if self._gave_up:
            return False
        data = read_progress(self.path)
        payload = hub_payload(data, pid=self._pid, repo_root=self._repo_root) if data else None
        if payload is None or payload == self._last_sent:
            return False
        try:
            self._post(payload)
        except Exception as exc:  # noqa: BLE001 — observability, never a gate on the walk
            if getattr(exc, "code", None) in GIVE_UP_HTTP_CODES:
                self._gave_up = True
            return False
        self._last_sent = payload
        self.sent += 1
        return True

    def _run(self) -> None:
        while not self._stop.wait(self._interval_s):
            self.relay_once()

    def __enter__(self) -> "HubRelay":
        clear_progress(self.path)  # a previous walk's leftovers are not this walk's
        self._thread = threading.Thread(target=self._run, name="codegraph-progress-relay",
                                        daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        clear_progress(self.path)


__all__ = [
    "DETAIL_MAX_CHARS", "GIVE_UP_HTTP_CODES", "HubRelay", "PHASE_CROSS_REFERENCES",
    "PROGRESS_FILE_ENV", "PROGRESS_REL", "RELAY_INTERVAL_S", "STAGE_MESSAGES", "STALE_AFTER_S",
    "ThrottledWriter", "WRITE_INTERVAL_S", "build_emitter", "clear_progress", "describe",
    "emit_stage", "emitter_from_env", "hub_payload", "json_progress_payload", "progress_path",
    "progress_payload", "read_progress", "stdout_emitter", "write_progress",
]
