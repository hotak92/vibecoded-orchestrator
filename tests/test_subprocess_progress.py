# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Live progress of a blocking child (``vco_lib.subprocess_progress``).

The decisions pinned here:

* the child's stdout reaches the caller line by line WHILE it runs, and the
  full stdout / stderr still come back (``communicate`` semantics, timeout
  included);
* output becomes throttled ``[VCO-EVENT] <token> start <line>`` lines that
  the launcher's reader accepts (phase ``start``, un-numbered token), with a
  repeat while the child is silent — the lines its stall notice counts;
* a download reports bytes done / total, and never invents a total;
* ``install.py::_run_logged_subprocess`` routes through all of it and prints
  nothing extra on a terminal.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from vco_lib import progress_event
from vco_lib import subprocess_progress as sp

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_SRC = REPO_ROOT / "launcher" / "src-tauri" / "vct-launcher-core" / "src"
UPDATE_PIPELINE = (REPO_ROOT / "launcher" / "src-tauri" / "src" / "commands"
                   / "update_pipeline.rs")
INSTALL_LINES = (REPO_ROOT / "launcher" / "src-tauri" / "vct-launcher-core" / "src"
                 / "install_lines.rs")


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _popen(code: str) -> "subprocess.Popen[str]":
    return subprocess.Popen(
        [sys.executable, "-u", "-c", code],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


# ── step_token / short_line / bytes_label ────────────────────────────────


def test_step_token_is_one_field_and_never_a_numbered_step():
    assert sp.step_token("pip-install") == "pip-install"
    assert sp.step_token("pip install -e (root)") == "pip-install-e-root"
    # `N/M` is the grammar of a NUMBERED step, which moves the percentage.
    assert "/" not in sp.step_token("4/10")
    assert sp.step_token("") == "child"
    assert " " not in sp.step_token("a b\tc")


def test_short_line_collapses_whitespace_and_keeps_the_last_redrawn_frame():
    assert sp.short_line("  Collecting   torch>=2.11.0 \n") == "Collecting torch>=2.11.0"
    assert sp.short_line("10%\r80%\r\n") == "80%"
    assert sp.short_line("\n") is None
    assert sp.short_line("   \r  \n") is None


def test_short_line_stays_under_the_consumers_detail_limit():
    """The launcher drops a detail of 200 bytes or more as a data dump."""
    rust = (CORE_SRC / "install_lines.rs").read_text(encoding="utf-8")
    limit = int(re.search(r"pub const DETAIL_MAX_BYTES: usize = (\d+);", rust).group(1))
    assert sp.MAX_DETAIL_BYTES < limit
    for long_line in ("x" * 5000, "è" * 5000, "模" * 5000):
        shown = sp.short_line(long_line)
        assert shown is not None and shown.endswith("…")
        assert len(shown.encode("utf-8")) <= sp.MAX_DETAIL_BYTES < limit


# ── LiveLineTicker ───────────────────────────────────────────────────────


def _ticker(clock, **kw):
    events: list[tuple[str, str, str]] = []
    ticker = sp.LiveLineTicker(
        "pip-install", emit=lambda s, p, d: events.append((s, p, d)), clock=clock, **kw,
    )
    return ticker, events


def test_ticker_emits_the_first_line_at_once_then_one_per_interval():
    clock = FakeClock()
    ticker, events = _ticker(clock, min_interval=3.0)
    ticker.feed("Collecting torch\n")
    clock.now += 1.0
    ticker.feed("Downloading torch-2.11.0 (2.4 GB)\n")      # inside the interval: held
    clock.now += 2.5
    ticker.feed("Installing collected packages: torch\n")    # due: supersedes the held one
    ticker.flush()                                            # nothing is held any more
    assert events == [
        ("pip-install", "start", "Collecting torch"),
        ("pip-install", "start", "Installing collected packages: torch"),
    ]


def test_the_line_before_a_long_silence_is_shown_when_its_interval_passes():
    """pip prints ``Collecting`` and ``Downloading`` a moment apart, then is
    silent for the whole download: the Downloading line must be shown — as a
    real line, seconds later, not half a minute later and not never."""
    clock = FakeClock()
    ticker, events = _ticker(clock, min_interval=3.0, heartbeat=30.0)
    ticker.feed("Collecting torch\n")
    clock.now += 0.01
    ticker.feed("Downloading torch-2.11.0 (2.4 GB)\n")
    clock.now += 0.5
    ticker.idle()                                             # the interval still runs
    assert events == [("pip-install", "start", "Collecting torch")]
    clock.now += 2.5
    ticker.idle()                                             # 3.01 s after the emit
    assert events[-1] == ("pip-install", "start", "Downloading torch-2.11.0 (2.4 GB)")
    ticker.idle()
    ticker.flush()
    assert len(events) == 2, "shown once"


def test_the_final_line_is_always_emitted():
    clock = FakeClock()
    ticker, events = _ticker(clock, min_interval=3.0)
    ticker.feed("Collecting torch\n")
    ticker.feed("Successfully installed torch-2.11.0\n")     # the child exits right after
    ticker.flush()
    assert events[-1] == ("pip-install", "start", "Successfully installed torch-2.11.0")
    ticker.flush()
    assert len(events) == 2


def test_ticker_ignores_blank_lines():
    clock = FakeClock()
    ticker, events = _ticker(clock)
    ticker.feed("\n")
    ticker.feed("   \n")
    assert events == []


def _idle(event):
    """An idle report as (seconds of real silence, text)."""
    step, phase, detail = event
    assert (step, phase) == ("pip-install", sp.IDLE_PHASE)
    seconds, text = detail.split(" ", 1)
    return int(seconds), text


def test_a_silent_child_is_reported_idle_with_the_time_since_its_last_output():
    """One multi-GB download is one line, then minutes of nothing. The
    report keeps the line on screen and says how long the child has REALLY
    been silent — it is not a fresh line, so it cannot reset a stall clock."""
    clock = FakeClock()
    ticker, events = _ticker(clock, min_interval=3.0, heartbeat=30.0)
    ticker.feed("Downloading torch-2.11.0 (2.4 GB)\n")
    clock.now += 11.0
    ticker.idle()                                             # 11 s: not yet
    assert len(events) == 1
    clock.now += 20.0
    ticker.idle()                                             # 31 s of silence
    assert _idle(events[-1]) == (31, "Downloading torch-2.11.0 (2.4 GB)")
    ticker.idle()                                             # just reported: nothing
    assert len(events) == 2
    clock.now += 30.0
    ticker.idle()
    # The silence keeps GROWING across reports: a hung child reaches any
    # stall window, however many reports were sent meanwhile.
    assert _idle(events[-1]) == (61, "Downloading torch-2.11.0 (2.4 GB)")
    for _ in range(20):
        clock.now += 30.0
        ticker.idle()
    assert _idle(events[-1])[0] == 661


def test_real_output_restarts_the_silence_and_is_a_real_line():
    """The other leg: a child that keeps printing is never reported idle,
    and after a silence its next line is an ordinary ``start`` line."""
    clock = FakeClock()
    ticker, events = _ticker(clock, min_interval=3.0, heartbeat=30.0)
    ticker.feed("Collecting torch\n")
    for i in range(30):                                       # a line every 10 s for 5 min
        clock.now += 10.0
        ticker.feed(f"Downloading part {i}\n")
        ticker.idle()
    assert all(phase == "start" for _, phase, _ in events)
    clock.now += 40.0
    ticker.idle()
    assert _idle(events[-1]) == (40, "Downloading part 29")
    clock.now += 5.0
    ticker.feed("Installing collected packages: torch\n")
    assert events[-1] == ("pip-install", "start", "Installing collected packages: torch")
    clock.now += 30.0
    ticker.idle()
    assert _idle(events[-1])[0] == 30, "counted from the new line, not from the old silence"


def test_ticker_says_the_child_is_running_when_it_printed_nothing_yet():
    clock = FakeClock()
    ticker, events = _ticker(clock, heartbeat=30.0)
    ticker.idle()
    assert events == []                                       # not silent long enough
    clock.now += 30.0
    ticker.idle()
    assert [_idle(e) for e in events] == [(30, "pip-install is running")]


def test_ticker_never_raises_when_the_emitter_fails():
    def boom(*_a):
        raise OSError("closed pipe")

    ticker = sp.LiveLineTicker("pip-install", emit=boom)
    ticker.feed("x\n")
    ticker.idle()


# ── ByteTicker ───────────────────────────────────────────────────────────


def _bytes(clock, name="qwen3-embedding:0.6b", **kw):
    events: list[tuple[str, str, str]] = []
    ticker = sp.ByteTicker(name, emit=lambda s, p, d: events.append((s, p, d)), clock=clock, **kw)
    return ticker, events


def test_byte_ticker_reports_first_throttled_and_final():
    clock = FakeClock()
    ticker, events = _bytes(clock, min_interval=2.0)
    ticker.update(0, 600)
    clock.now += 0.5
    ticker.update(100, 600)       # throttled
    clock.now += 2.0
    ticker.update(300, 600)       # due
    clock.now += 0.1
    ticker.update(600, 600)       # complete: always
    ticker.update(600, 600)       # complete again: once is enough
    assert events == [
        ("model-download", "bytes", "0 600 qwen3-embedding:0.6b"),
        ("model-download", "bytes", "300 600 qwen3-embedding:0.6b"),
        ("model-download", "bytes", "600 600 qwen3-embedding:0.6b"),
    ]


def test_byte_ticker_never_invents_a_total():
    clock = FakeClock()
    ticker, events = _bytes(clock)
    ticker.update(5, None)
    clock.now += 5
    ticker.update(9, 0)
    assert [d for _, _, d in events] == [
        "5 0 qwen3-embedding:0.6b",
        "9 0 qwen3-embedding:0.6b",
    ]


def test_byte_ticker_name_cannot_break_the_line():
    ticker, events = _bytes(FakeClock(), name="my\nmodel  v2")
    ticker.update(1, 2)
    assert events == [("model-download", "bytes", "1 2 my model v2")]


def test_byte_reports_match_the_rust_parser():
    """Parity with ``DownloadBytes::parse`` (``install_lines.rs``): the same
    step token, the same phase, and ``<done> <total> <name>`` in that order
    with the name last (it may contain spaces)."""
    rust = (CORE_SRC / "install_lines.rs").read_text(encoding="utf-8")
    assert re.search(r'pub const DOWNLOAD_STEP: &str = "([^"]+)";', rust).group(1) == sp.DOWNLOAD_STEP
    assert re.search(r'pub const BYTES_PHASE: &str = "([^"]+)";', rust).group(1) == sp.BYTES_PHASE
    parse = rust[rust.index("pub fn parse(event: &EventLine<'_>)"):]
    parse = parse[:parse.index("\n    }\n")]
    assert "event.detail.splitn(3, ' ')" in parse
    assert parse.index("let done =") < parse.index("let total =") < parse.index("let name =")
    # …and the case the Rust tests pin parses to the same fields here.
    m = re.search(r'"\[VCO-EVENT\] model-download bytes (\d+) (\d+) ([^"]+)"', rust)
    assert m, "the Rust byte-report case moved; update this parity test"
    events: list[tuple[str, str, str]] = []
    sp.ByteTicker(m.group(3), emit=lambda s, p, d: events.append((s, p, d))).update(
        int(m.group(1)), int(m.group(2)))
    assert progress_event.format_event(*events[0]).rstrip("\n") == m.group(0).strip('"')


# ── communicate_streaming ────────────────────────────────────────────────


def test_lines_arrive_while_the_child_is_still_running():
    """The first line must reach the caller BEFORE the child exits — with
    ``communicate()`` it arrived only afterwards."""
    proc = _popen(
        "import sys, time\n"
        "print('first', flush=True)\n"
        "time.sleep(1.5)\n"
        "print('second', flush=True)\n"
    )
    seen: list[tuple[str, bool]] = []
    out, err = sp.communicate_streaming(
        proc, timeout=30,
        on_line=lambda line: seen.append((line.strip(), proc.poll() is None)),
    )
    assert out.splitlines() == ["first", "second"]
    assert err == ""
    assert seen[0] == ("first", True), seen
    assert [text for text, _ in seen] == ["first", "second"]
    assert proc.returncode == 0


def test_the_full_output_of_both_streams_is_returned():
    """A child that floods BOTH pipes past the OS buffer must not deadlock,
    and every byte comes back."""
    proc = _popen(
        "import sys\n"
        "for i in range(4000):\n"
        "    sys.stdout.write('o%05d ' % i + 'x' * 60 + '\\n')\n"
        "    sys.stderr.write('e%05d ' % i + 'y' * 60 + '\\n')\n"
        "sys.exit(3)\n"
    )
    out, err = sp.communicate_streaming(proc, timeout=60)
    assert proc.returncode == 3
    assert len(out.splitlines()) == 4000 and out.splitlines()[-1].startswith("o03999")
    assert len(err.splitlines()) == 4000 and err.splitlines()[-1].startswith("e03999")


def test_on_idle_is_called_while_the_child_is_silent():
    proc = _popen("import time; time.sleep(1.0)")
    idles: list[float] = []
    sp.communicate_streaming(
        proc, timeout=30, on_idle=lambda: idles.append(time.monotonic()), poll_interval=0.1,
    )
    assert len(idles) >= 3


def test_timeout_raises_with_the_output_so_far_and_leaves_the_kill_to_the_caller():
    proc = _popen("import time; print('started', flush=True); time.sleep(30)")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        sp.communicate_streaming(proc, timeout=1.0, poll_interval=0.1)
    assert time.monotonic() - started < 10
    assert "started" in (exc.value.output or "")
    assert proc.poll() is None, "communicate semantics: the child is not killed for the caller"
    sp.kill_and_reap(proc)
    assert proc.poll() is not None


def test_output_the_text_layer_cannot_decode_does_not_block_the_child():
    """A child that prints a byte the pipe's encoding rejects and then keeps
    printing past the OS pipe buffer must still be drained to its exit —
    not left blocked on a full pipe until the timeout."""
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c",
         "import sys\n"
         "sys.stdout.buffer.write(b'good line\\n')\n"
         "sys.stdout.buffer.write(b'bad \\xff byte\\n')\n"
         "sys.stdout.buffer.write(b'x' * 300000 + b'\\n')\n"
         "sys.stdout.buffer.flush()\n"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="ascii",
    )
    started = time.monotonic()
    out, _ = sp.communicate_streaming(proc, timeout=60)
    assert time.monotonic() - started < 30, "the child was left blocked on a full pipe"
    assert proc.returncode == 0
    assert out.splitlines()[0] == "good line"


def test_a_failing_callback_does_not_stop_the_drain():
    proc = _popen("print('a'); print('b')")

    def boom(_line):
        raise RuntimeError("reporter bug")

    out, _ = sp.communicate_streaming(proc, timeout=30, on_line=boom, on_idle=boom)
    assert out.splitlines() == ["a", "b"]


# ── the events are ones the launcher's reader accepts ────────────────────


def test_live_events_pass_the_rust_readers_phase_filter(monkeypatch, capsys):
    """End to end over the REAL emitter: a fed line becomes one stdout line
    with the grammar prefix, an un-numbered token and a phase the Rust
    reader forwards (it drops everything but ``start`` / ``ok``)."""
    src = UPDATE_PIPELINE.read_text(encoding="utf-8")
    forwarded = set(re.findall(r'phase != "(\w+)"', src))
    assert forwarded == {"start", "ok"}, "the Rust phase filter moved; re-check LIVE_PHASE"
    assert sp.LIVE_PHASE in forwarded
    assert sp.BYTES_PHASE not in forwarded, "a byte report is numbers, never shown as text"

    monkeypatch.setenv(progress_event.STREAM_ENV, "1")
    sp.LiveLineTicker("pip-install").feed("Downloading torch-2.11.0-cp312-win_amd64.whl (2.4 GB)\n")
    line = capsys.readouterr().out
    assert line.startswith(progress_event.EVENT_PREFIX)
    step, phase, detail = line[len(progress_event.EVENT_PREFIX):].rstrip("\n").split(
        " ", progress_event.EVENT_FIELD_COUNT - 1)
    assert (step, phase) == ("pip-install", "start")
    assert detail == "Downloading torch-2.11.0-cp312-win_amd64.whl (2.4 GB)"
    assert "/" not in step, "a numbered step tag would move the percentage"


def test_nothing_is_printed_without_the_stream_gate(monkeypatch, capsys):
    monkeypatch.delenv(progress_event.STREAM_ENV, raising=False)
    sp.LiveLineTicker("pip-install").feed("Collecting torch\n")
    sp.ByteTicker("m").update(1, 2)
    assert capsys.readouterr().out == ""


def test_the_stall_notice_counts_real_lines_and_not_idle_reports():
    """The launcher's stall watchdog is fed by every stdout line of
    install.py EXCEPT an idle report, whose seconds of real silence set the
    clock instead — so a hung child is still reported as stalled."""
    src = UPDATE_PIPELINE.read_text(encoding="utf-8")
    loop = src[src.index("let read_stdout = async {"):]
    loop = loop[:loop.index("let Some(window) = stream_to else")]
    assert "IdleReport::parse" in loop
    assert ".note_silent_for(" in loop and ".note_progress()" in loop
    assert loop.index("IdleReport::parse") < loop.index(".note_progress()"), (
        "the idle report must be recognised before a line is counted as progress"
    )
    lines = INSTALL_LINES.read_text(encoding="utf-8")
    assert re.search(r'pub const IDLE_PHASE: &str = "(\w+)";', lines).group(1) == sp.IDLE_PHASE


# ── install.py::_run_logged_subprocess ───────────────────────────────────


@pytest.fixture(scope="module")
def install_module():
    spec = importlib.util.spec_from_file_location(
        "install_under_test_progress", REPO_ROOT / "install.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["install_under_test_progress"] = mod
    spec.loader.exec_module(mod)
    return mod


_CHILD = (
    "import sys, time\n"
    "print('Collecting torch>=2.11.0', flush=True)\n"
    "time.sleep(0.3)\n"
    "print('Downloading torch-2.11.0 (2.4 GB)', flush=True)\n"
    "sys.stderr.write('WARNING: something\\n')\n"
)


def test_run_logged_subprocess_streams_events_and_keeps_the_full_output(
        install_module, monkeypatch, capsys):
    monkeypatch.setenv(progress_event.STREAM_ENV, "1")
    result = install_module._run_logged_subprocess(
        [sys.executable, "-u", "-c", _CHILD],
        step="4/10", phase_label="pip-install", timeout=60,
        show_dots_after_seconds=None,
    )
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "Collecting torch>=2.11.0", "Downloading torch-2.11.0 (2.4 GB)"]
    assert result.stderr.strip() == "WARNING: something"
    events = [l for l in capsys.readouterr().out.splitlines()
              if l.startswith(progress_event.EVENT_PREFIX)]
    assert events and events[0] == "[VCO-EVENT] pip-install start Collecting torch>=2.11.0"


def test_run_logged_subprocess_prints_no_events_on_a_terminal_run(
        install_module, monkeypatch, capsys):
    monkeypatch.delenv(progress_event.STREAM_ENV, raising=False)
    install_module._run_logged_subprocess(
        [sys.executable, "-u", "-c", _CHILD],
        step="4/10", phase_label="pip-install", timeout=60,
        show_dots_after_seconds=None,
    )
    assert progress_event.EVENT_PREFIX not in capsys.readouterr().out


def test_run_logged_subprocess_timeout_kills_the_child(install_module):
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        install_module._run_logged_subprocess(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            step="test/0", phase_label="slow", timeout=1,
            on_failure="raise", show_dots_after_seconds=None,
        )
    assert time.monotonic() - started < 15
