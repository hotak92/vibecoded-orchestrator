# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.96 WP-8 — the three WP-1 review NOTEs in ``vco_lib/child_process.py``.

NOTE-1 (relay / ``VCO_PROGRESS_STREAM`` gate asymmetry) and NOTE-3 (alleged
>8 KB line splits) were adjudicated DOCUMENT-AS-ACCEPTED, with the reasoning
recorded in the module docstring — NOTE-1's asymmetry is by design (a piped
reader has no other way to see the child's progress) and NOTE-3's split
premise is not reproducible (``readline`` returns complete lines). This file
pins the two behaviours those verdicts depend on, and red-proofs the one
structural fix: NOTE-2, the non-blocking relay flush.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import child_process  # noqa: E402
from vco_lib.child_process import run_child_logged  # noqa: E402


class _Capture(io.StringIO):
    """Non-TTY capture stand-in for ``sys.stdout`` (no real fd — also covers
    the fallback arm of the NOTE-2 flush when ``fileno`` is unavailable)."""

    def isatty(self) -> bool:
        return False


# ─── NOTE-2: a stalled reader must not wedge the drain loop ──────────────

# The child floods event lines far past the ~64 KiB OS pipe capacity while
# the "parent reader" (the read end of our pipe) deliberately never reads.
_FLOOD_CHILD = (
    "import sys\n"
    "for i in range(600):\n"
    "    sys.stdout.write('[VCO-EVENT] flood step ok %d ' % i + 'z' * 200 + '\\n')\n"
)


@pytest.mark.parametrize("on_a_thread", [
    pytest.param(False, marks=pytest.mark.skipif(
        os.name == "nt", reason="Windows always relays on the thread")),
    True,
])
def test_note2_relay_flush_does_not_wedge_when_the_parent_pipe_is_full(
    tmp_path, monkeypatch, on_a_thread
):
    """The 2026-09-20 hang, replayed one layer up: with a BLOCKING flush a
    full parent pipe parks the drain loop forever; with the NOTE-2
    non-blocking flush the drain completes and drops the undeliverable
    lines instead. ``on_a_thread`` is the Windows way (v0.2.113)."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(child_process, "_RELAY_ON_A_THREAD", on_a_thread, raising=False)
    monkeypatch.setattr(child_process, "_RELAY_FINISH_S", 1.0, raising=False)

    r, w = os.pipe()
    wfile = os.fdopen(w, "wb", closefd=False)
    parent_stdout = io.TextIOWrapper(wfile, encoding="utf-8", newline="\n")

    def relay_in_thread() -> None:
        old = sys.stdout
        sys.stdout = parent_stdout
        try:
            run_child_logged(
                [sys.executable, "-c", _FLOOD_CHILD],
                log_stem="note2-flood",
                check=True,
            )
        finally:
            sys.stdout = old

    worker = threading.Thread(target=relay_in_thread, daemon=True)
    worker.start()
    # 600 lines x ~230 B ≈ 138 KiB against a 64 KiB pipe: a blocking flush
    # would wedge within the first hundred lines. 30 s is generous for the
    # non-blocking path (the child finishes in well under a second).
    worker.join(timeout=30)
    assert not worker.is_alive(), (
        "the drain loop wedged on a full parent pipe — the NOTE-2 "
        "non-blocking flush is not in effect"
    )

    # The read end was never drained while the child ran. Everything the
    # relay managed to push before the buffer filled is still in the pipe:
    # read it, and confirm relayed prefix is intact, ordered event lines.
    received = os.read(r, 1 << 16)
    os.close(r)  # the leftover of a partial write now fails instead of waiting
    with contextlib.suppress(OSError):
        parent_stdout.close()
    os.close(w)
    assert received.startswith(b"[VCO-EVENT] flood step ok 0 ")
    assert b"\n" in received  # line-oriented: no partial garbage fused

    # The LOG is the part that must be complete regardless of the parent:
    # the drain kept draining, so the child never blocked on its own output.
    logs = list((tmp_path / "logs").glob("note2-flood-*.log"))
    assert len(logs) == 1
    body = logs[0].read_bytes()
    # (startswith, not count-in-bytes: the argv header quotes the child code,
    # which itself contains the marker string.)
    logged = sum(
        1 for line in body.splitlines() if line.startswith(b"[VCO-EVENT] flood step ok ")
    )
    assert logged == 600


def test_note2_blocking_flag_is_restored_after_each_flush(tmp_path, monkeypatch):
    """The non-blocking dance must not leave the parent's stdout fd flipped:
    a fresh pipe is blocking by default, so "still blocking after the run"
    proves the finally-restore ran."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    r, w = os.pipe()
    wfile = os.fdopen(w, "wb", closefd=False)
    parent_stdout = io.TextIOWrapper(wfile, encoding="utf-8", newline="\n")
    flags_after: dict[str, bool] = {}

    def relay_in_thread() -> None:
        old = sys.stdout
        sys.stdout = parent_stdout
        try:
            run_child_logged(
                [sys.executable, "-c",
                 "import sys; sys.stdout.write('[VCO-EVENT] one ok\\n')"],
                log_stem="note2-flag",
                check=True,
            )
        finally:
            sys.stdout = old
            flags_after["blocking"] = os.get_blocking(w)
            parent_stdout.close()
            wfile.close()  # closefd=False: does NOT close the fd...
            os.close(w)  # ...so close it here, or the reader below never EOFs

    worker = threading.Thread(target=relay_in_thread, daemon=True)
    worker.start()
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert flags_after["blocking"] is True, (
        "the relay left the parent's stdout fd non-blocking"
    )
    got = b""
    while True:
        chunk = os.read(r, 1 << 16)
        if not chunk:
            break
        got += chunk
    os.close(r)
    assert got == b"[VCO-EVENT] one ok\n"


def test_a_pipe_that_cannot_be_switched_does_not_end_the_child(tmp_path, monkeypatch):
    """Windows refuses to switch a pipe that still holds unread data. That
    error left the drain loop and the child was ended two lines in."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(child_process, "_RELAY_ON_A_THREAD", False, raising=False)
    r, w = os.pipe()

    def refuse(_fd, _blocking):
        raise OSError(231, "all pipe instances are busy")

    with os.fdopen(r, "rb") as reader:
        with io.TextIOWrapper(os.fdopen(w, "wb"), encoding="utf-8", newline="\n") as out:
            monkeypatch.setattr(sys, "stdout", out)
            monkeypatch.setattr(os, "set_blocking", refuse)
            done = run_child_logged(
                [sys.executable, "-c",
                 "for i in range(3): print('[VCO-EVENT] step ok', i)"],
                log_stem="note2-refused", check=True,
            )
            monkeypatch.undo()
        assert done.returncode == 0
        assert reader.read() == b"".join(b"[VCO-EVENT] step ok %d\n" % i for i in range(3))


def test_the_relay_thread_delivers_every_line_in_order_before_the_run_returns(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(child_process, "_RELAY_ON_A_THREAD", True, raising=False)
    cap = _Capture()
    monkeypatch.setattr(sys, "stdout", cap)
    run_child_logged(
        [sys.executable, "-c",
         "import os\nfor i in range(200): os.write(1, b'[VCO-EVENT] step ok %d\\r\\n' % i)"],
        log_stem="note2-order", check=True,
    )
    assert cap.getvalue() == "".join(f"[VCO-EVENT] step ok {i}\n" for i in range(200))


def test_the_relay_thread_prints_nothing_after_it_gave_up(monkeypatch):
    """A reader that stopped reading: the lines left over must not come out
    between what the caller prints next."""
    import threading

    monkeypatch.setattr(child_process, "_RELAY_FINISH_S", 0.2)
    reads, written = threading.Event(), []

    class _Stuck:
        def write(self, text):
            reads.wait(10)
            written.append(text)

        def flush(self):
            return None

        def fileno(self):
            raise OSError

    relay = child_process._RelayThread(_Stuck())
    for i in range(3):
        relay.write(f"line {i}\n")
    relay.finish()
    reads.set()
    relay._thread.join(10)
    assert not relay._thread.is_alive()
    assert written == ["line 0\n"]


# ─── NOTE-3 + NOTE-1 pins (documented-as-accepted) ───────────────────────


def test_note3_single_huge_event_line_relays_complete(tmp_path, monkeypatch):
    """``readline`` returns complete lines (a 100 KB line arrives as ONE
    result — the premise of the WP-1 review's NOTE-3 was that it splits).
    This pins the documented behaviour: the relayed text is the WHOLE line,
    byte-for-byte, with no synthesized boundary inside it."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    payload = "[VCO-EVENT] huge step ok " + ("A" * 100_000) + "\n"
    child = (  # built in the child: a Windows command line ends at 32 KB
        "import sys\n"
        "sys.stdout.write('[VCO-EVENT] huge step ok ' + 'A' * 100_000 + '\\n')\n"
        "sys.stdout.write('[VCO-EVENT] sentinel done\\n')\n"
    )
    cap = _Capture()
    monkeypatch.setattr(sys, "stdout", cap)
    run_child_logged(
        [sys.executable, "-c", child], log_stem="note3-huge", check=True
    )
    text = cap.getvalue()
    assert payload in text, "the relayed event line must be complete"
    assert "[VCO-EVENT] sentinel done\n" in text
    assert text.count("[VCO-EVENT] huge step ok ") == 1


def test_note3_eof_tail_without_newline_is_relayed_with_synthesized_newline(
    tmp_path, monkeypatch
):
    """The one real NOTE-3 edge: a final line with no trailing newline must
    not sit in a buffer forever — the launcher reads line-oriented."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    cap = _Capture()
    monkeypatch.setattr(sys, "stdout", cap)
    run_child_logged(
        [sys.executable, "-c",
         "import sys; sys.stdout.write('[VCO-EVENT] tail ok no-newline')"],
        log_stem="note3-tail",
        check=True,
    )
    assert cap.getvalue().endswith("[VCO-EVENT] tail ok no-newline\n")


def test_note1_relay_is_not_gated_on_vco_progress_stream(tmp_path, monkeypatch):
    """NOTE-1, accepted-as-designed: the relay fires whenever the parent
    stdout is not a TTY, with NO env gate (the gate belongs to install.py's
    own emitter). If this pin ever needs to flip, re-read the module
    docstring first — the WP-1 suite pins the same behaviour."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("VCO_PROGRESS_STREAM", raising=False)
    cap = _Capture()
    monkeypatch.setattr(sys, "stdout", cap)
    run_child_logged(
        [sys.executable, "-c",
         "import sys; sys.stdout.write('[VCO-EVENT] ungated ok\\n')"],
        log_stem="note1-ungated",
        check=True,
    )
    assert "[VCO-EVENT] ungated ok\n" in cap.getvalue()
