# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Live progress of a blocking child: its output line by line, and bytes of
a download, as ``[VCO-EVENT]`` lines the launcher shows while it waits.

WHY: ``install.py`` used to run pip through ``proc.communicate()``, which
hands back the output only when pip exits. A PyTorch install is half an hour
of multi-GB wheels, so the launcher's update overlay showed one sentence for
the whole time and — having seen no stdout line for ten minutes — said the
update "may be stalled" during a healthy download.

Three pieces, each usable alone:

* :func:`communicate_streaming` — ``Popen.communicate(timeout=…)`` that also
  calls ``on_line`` for every stdout line as it is printed, and ``on_idle``
  while the child is silent. Same return value (the FULL stdout and stderr)
  and the same ``TimeoutExpired``.
* :class:`LiveLineTicker` — turns those lines into throttled events: at most
  one per ``min_interval`` (a line held back is emitted when the interval has
  passed, and the last one when the child ends — never dropped), plus an
  ``idle`` report every ``heartbeat`` seconds while the child prints nothing
  (one long download is one line followed by minutes of silence).
* :class:`ByteTicker` — the same for a download: bytes done and the real
  total, as numbers the launcher formats (``393.2 MB / 609.5 MB``) and
  draws as a bar.

THE EVENTS. The grammar and the env gate are ``vco_lib.progress_event``'s;
the consumer is ``launcher/src-tauri/vct-launcher-core/src/install_lines.rs``.

* ``[VCO-EVENT] <token> start <text>`` — an output line. ``<token>`` is an
  UN-NUMBERED step token (``pip-install``): the launcher shows such an event
  as LINE 2 under the current numbered step and leaves the step's name and
  the percentage alone. The phase is ``start`` because the launcher forwards
  only ``start`` / ``ok`` text to its progress display.
* ``[VCO-EVENT] model-download bytes <done> <total> <name>`` — a download's
  position (``<total>`` is ``0`` when unknown). Numbers, not a sentence: the
  byte rendering has ONE home, in Rust (``units::human_bytes``), so nothing
  here formats megabytes.

* ``[VCO-EVENT] <token> idle <seconds> <text>`` — the child is running and
  has printed nothing for ``<seconds>`` (``<text>`` is its last line, or
  "<label> is running"). The launcher keeps showing the text, and sets its
  stall clock to "last real output ``<seconds>`` ago" instead of to "now".

THE STALL NOTICE. Every other stdout line counts as activity for the
launcher's stall notice (``update_pipeline.rs``). An ``idle`` report does
NOT: it carries how long the child has really been silent, so a child that
hangs is still reported as "may be stalled" after the stall window — the
runner being alive says nothing about the child making progress.

These events go to stdout ONLY, never to ``install.jsonl``: one line every
few seconds for half an hour is a progress display, not an install record.
On a terminal (``VCO_PROGRESS_STREAM`` unset) nothing is printed at all.

Soft-fail is absolute, as in ``progress_event``: a progress tick never fails
the operation it reports on.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from typing import IO, Callable, Optional

from vco_lib import progress_event

__all__ = [
    "ByteTicker",
    "LiveLineTicker",
    "communicate_live",
    "communicate_streaming",
    "kill_and_reap",
    "short_line",
    "step_token",
]

#: The phase every live event carries: the launcher's reader forwards only
#: ``start`` and ``ok`` (``update_pipeline.rs``, the ``phase != "start"``
#: filter), and a line of a step that is still running is not an ``ok``.
LIVE_PHASE = "start"

#: The phase of a "still running, silent for N seconds" report. MUST MATCH
#: ``IDLE_PHASE`` in ``launcher/src-tauri/vct-launcher-core/src/install_lines.rs``
#: (``IdleReport::parse``; parity: ``tests/test_subprocess_progress.py``).
IDLE_PHASE = "idle"

#: Byte bound of an event's text. The consumer shows a detail only when it
#: is under 200 bytes (``install_lines.rs::DETAIL_MAX_BYTES``) — a longer one
#: is treated as a data dump and dropped, so a producer must stay below it.
MAX_DETAIL_BYTES = 180

_TOKEN_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def step_token(label: str) -> str:
    """``label`` as an un-numbered event step token.

    The token is one whitespace-free field of the event line, and it must
    never read as a NUMBERED step (``N/M`` moves the launcher's percentage),
    so everything outside ``[A-Za-z0-9_.-]`` — the slash included — becomes
    a dash.
    """
    token = re.sub(r"-{2,}", "-", _TOKEN_UNSAFE.sub("-", label or "")).strip("-")
    return token or "child"


def short_line(raw: str) -> Optional[str]:
    """One output line as event text, or ``None`` when it shows nothing.

    Whitespace runs collapse (the consumer is line-oriented), a line redrawn
    with carriage returns keeps its last frame, and the result is cut to
    :data:`MAX_DETAIL_BYTES` on a character boundary.
    """
    frames = [f for f in (raw or "").replace("\n", "").split("\r") if f.strip()]
    if not frames:
        return None
    text = " ".join(frames[-1].split())
    if not text:
        return None
    encoded = text.encode("utf-8")
    if len(encoded) <= MAX_DETAIL_BYTES:
        return text
    cut = encoded[: MAX_DETAIL_BYTES - 3].decode("utf-8", errors="ignore").rstrip()
    return cut + "…"


class LiveLineTicker:
    """Throttled ``[VCO-EVENT]`` lines from a child's output.

    ``feed(line)`` for each output line (any thread); ``idle()`` whenever
    the caller notices the child is still running (any thread);
    ``flush()`` when the child has ended.

    The first line is emitted at once; after that at most one per
    ``min_interval`` seconds. A line that arrives inside the interval is
    HELD (the newest one wins) and emitted by the next ``idle()`` once the
    interval has passed, or by ``flush()`` — so the line printed right
    before a long silence (pip's ``Downloading torch (2.4 GB)``) is shown.

    While the child prints nothing for ``heartbeat`` seconds, ``idle()``
    emits an :data:`IDLE_PHASE` report: the seconds since the child's last
    real output, then its last line (or "<label> is running" when it has
    printed nothing). The reader keeps the text on screen; the seconds are
    what its stall notice goes by, so the report never hides a child that
    stopped making progress.
    """

    def __init__(
        self,
        label: str,
        *,
        min_interval: float = 3.0,
        heartbeat: float = 30.0,
        emit: Callable[[str, str, str], None] = progress_event.emit,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._label = label
        self._token = step_token(label)
        self._min_interval = min_interval
        self._heartbeat = heartbeat
        self._emit = emit
        self._clock = clock
        self._lock = threading.Lock()
        self._started = clock()
        #: When a line (or an idle report) was last emitted.
        self._last_emit: Optional[float] = None
        #: When the child last printed a line (blank lines do not count).
        self._last_output: Optional[float] = None
        self._last_text: Optional[str] = None
        #: The newest line held back by the throttle.
        self._held: Optional[str] = None

    def feed(self, raw_line: str) -> None:
        try:
            with self._lock:
                now = self._clock()
                text = short_line(raw_line)
                if text is None:
                    return
                self._last_output = now
                self._last_text = text
                if self._last_emit is not None and now - self._last_emit < self._min_interval:
                    self._held = text
                    return
                self._held = None
                self._last_emit = now
            self._emit(self._token, LIVE_PHASE, text)
        except Exception:  # noqa: BLE001 — a progress tick never fails its caller
            pass

    def idle(self) -> None:
        try:
            with self._lock:
                now = self._clock()
                since = self._last_emit if self._last_emit is not None else self._started
                if self._held is not None:
                    if now - since < self._min_interval:
                        return
                    phase, text, self._held = LIVE_PHASE, self._held, None
                elif now - since < self._heartbeat:
                    return
                else:
                    last_output = (
                        self._last_output if self._last_output is not None else self._started
                    )
                    silent = max(0, int(now - last_output))
                    phase = IDLE_PHASE
                    text = f"{silent} {self._last_text or f'{self._label} is running'}"
                self._last_emit = now
            self._emit(self._token, phase, text)
        except Exception:  # noqa: BLE001
            pass

    def flush(self) -> None:
        """The child ended: emit the line still held back, if any."""
        try:
            with self._lock:
                text, self._held = self._held, None
                if text is None:
                    return
                self._last_emit = self._clock()
            self._emit(self._token, LIVE_PHASE, text)
        except Exception:  # noqa: BLE001
            pass


#: MUST MATCH ``DOWNLOAD_STEP`` / ``BYTES_PHASE`` in
#: ``launcher/src-tauri/vct-launcher-core/src/install_lines.rs``.
DOWNLOAD_STEP = "model-download"
BYTES_PHASE = "bytes"


class ByteTicker:
    """Throttled byte reports of one download:
    ``[VCO-EVENT] model-download bytes <done> <total> <name>``.

    ``update(done, total)`` from the download loop, as often as it likes:
    the first call and the completing one are always emitted, the others at
    most once per ``min_interval`` seconds. With no real total (``None`` or
    ``0``) the report carries ``0`` and the launcher shows the bytes done
    with no bar — a total is never invented. MUST MATCH
    ``DownloadBytes::parse`` (``install_lines.rs``).
    """

    def __init__(
        self,
        name: str,
        *,
        min_interval: float = 2.0,
        emit: Callable[[str, str, str], None] = progress_event.emit,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # The name is the report's last field and may contain spaces, never
        # a line break (the consumer is line-oriented).
        self._name = " ".join((name or "").split()) or "file"
        self._min_interval = min_interval
        self._emit = emit
        self._clock = clock
        self._last_emit: Optional[float] = None
        self._completed = False

    def update(self, done: int, total: Optional[int]) -> None:
        try:
            now = self._clock()
            real_total = int(total) if total and total > 0 else 0
            done = max(int(done), 0)
            complete = real_total > 0 and done >= real_total
            if complete and self._completed:
                return
            due = (
                self._last_emit is None
                or complete
                or now - self._last_emit >= self._min_interval
            )
            if not due:
                return
            self._last_emit = now
            self._completed = complete
            self._emit(DOWNLOAD_STEP, BYTES_PHASE, f"{done} {real_total} {self._name}")
        except Exception:  # noqa: BLE001
            pass


def _pump(stream: Optional[IO[str]], sink: list[str],
          on_line: Optional[Callable[[str], None]]) -> None:
    """Read ``stream`` to EOF into ``sink``, reporting each line."""
    if stream is None:
        return
    try:
        for line in iter(stream.readline, ""):
            sink.append(line)
            if on_line is not None:
                try:
                    on_line(line)
                except Exception:  # noqa: BLE001 — reporting never stops the drain
                    pass
    except (OSError, ValueError):
        # A closed or broken pipe, or bytes the text layer cannot decode
        # (UnicodeDecodeError is a ValueError): what was read is what there
        # is — but the pipe must still be emptied, or a child that keeps
        # printing blocks on a full pipe until the timeout kills it.
        _drain_undecoded(stream)


def _drain_undecoded(stream: IO[str]) -> None:
    """Read the rest of ``stream``'s bytes to EOF and drop them. Never raises."""
    raw = getattr(stream, "buffer", None)
    if raw is None:
        return
    try:
        while raw.read(65536):
            pass
    except (OSError, ValueError):
        pass


def communicate_streaming(
    proc: "subprocess.Popen[str]",
    *,
    timeout: Optional[float],
    on_line: Optional[Callable[[str], None]] = None,
    on_idle: Optional[Callable[[], None]] = None,
    poll_interval: float = 0.5,
) -> tuple[str, str]:
    """``proc.communicate(timeout=timeout)`` with the output reported live.

    ``proc`` must have been opened with ``stdout=PIPE, stderr=PIPE,
    text=True``. Both pipes are drained on their own threads for the whole
    run (a child that fills one pipe while only the other is read blocks
    forever), ``on_line`` gets every stdout line as it arrives, and
    ``on_idle`` is called about every ``poll_interval`` seconds while the
    child runs.

    Returns ``(stdout, stderr)`` complete, exactly what ``communicate`` would
    have returned. Raises ``subprocess.TimeoutExpired`` (carrying the output
    read so far) when the child has not exited AND closed its pipes within
    ``timeout`` seconds — the child is left running, as with ``communicate``;
    the caller kills it (see :func:`kill_and_reap`).
    """
    out: list[str] = []
    err: list[str] = []
    readers = [
        threading.Thread(target=_pump, args=(proc.stdout, out, on_line), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, err, None), daemon=True),
    ]
    for reader in readers:
        reader.start()

    deadline = None if timeout is None else time.monotonic() + timeout

    def remaining() -> Optional[float]:
        return None if deadline is None else deadline - time.monotonic()

    def timed_out() -> "subprocess.TimeoutExpired":
        return subprocess.TimeoutExpired(
            proc.args, timeout if timeout is not None else 0.0,
            output="".join(out), stderr="".join(err),
        )

    while True:
        left = remaining()
        if left is not None and left <= 0:
            raise timed_out()
        try:
            proc.wait(timeout=poll_interval if left is None else min(poll_interval, left))
            break
        except subprocess.TimeoutExpired:
            if on_idle is not None:
                try:
                    on_idle()
                except Exception:  # noqa: BLE001
                    pass

    # The child exited; its pipes reach EOF once every holder closed them
    # (a grandchild can keep one open). `communicate` waits for that inside
    # the same timeout, and so does this.
    for reader in readers:
        left = remaining()
        reader.join(None if left is None else max(left, 0.0))
        if reader.is_alive():
            raise timed_out()
    return "".join(out), "".join(err)


def communicate_live(
    proc: "subprocess.Popen[str]", label: str, timeout: Optional[float],
) -> tuple[str, str]:
    """:func:`communicate_streaming` with the child's stdout reported as
    throttled ``[VCO-EVENT] <label> start <line>`` events
    (:class:`LiveLineTicker`): each shown line, the last one always, and an
    ``idle`` report every 30 s while the child is silent. On a terminal
    nothing is printed. The one call ``install.py::_run_logged_subprocess``
    makes."""
    live = LiveLineTicker(label)
    try:
        return communicate_streaming(proc, timeout=timeout, on_line=live.feed, on_idle=live.idle)
    finally:
        live.flush()


def kill_and_reap(proc: "subprocess.Popen[str]", *, grace: float = 5.0) -> None:
    """Kill a child whose :func:`communicate_streaming` timed out and wait
    for it. Never raises. (Not ``proc.communicate()``: the reader threads
    still own the pipes, and they end by themselves once the kill closes
    them.)"""
    try:
        proc.kill()
        proc.wait(timeout=grace)
    except (subprocess.TimeoutExpired, OSError):
        pass
