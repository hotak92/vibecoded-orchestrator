"""The analyzer's ``--json-progress`` lines carry REAL file counters.

The launcher's code-graph build shows "Code graph: n / N files" with a bar
(launcher audit #1). A bar is drawn only from a real total, so the per-file
line must carry ``seen`` / ``total`` themselves — the ``progress`` fraction
alone cannot give them back. The emitters live in
``vco_lib.codegraph_walk_progress`` (the analyzer holds one call: its line
ratchet only goes down). These tests pin:

* the payload builder (bounded fraction, counters only when both are real,
  ``phase`` only when named) and the stdout emitter built on it;
* which emitter the analyzer gets for which request (stdout, file, both, none);
* that the per-file loop passes its own counters, and that the stage after the
  last file (cross-references) is named — at the source level, because running
  ``analyze_repository`` / ``main()`` needs a live Weaviate;
* that the phase name the launcher reads is the one the analyzer writes.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

from vco_lib import codegraph_walk_progress as wp

_REPO_ROOT = Path(__file__).parent.parent
_ANALYZER_PATH = _REPO_ROOT / "templates" / "scripts" / "analyze_code_graph.py"
_RUST_READER = (_REPO_ROOT / "launcher" / "src-tauri" / "vct-launcher-core" / "src"
                / "analyzer_progress.rs")


def test_per_file_line_carries_the_real_counters() -> None:
    p = wp.json_progress_payload(0.25, "Analyzing a/b.py", "a/b.py", "python", seen=5, total=20)
    assert p == {"progress": 0.25, "message": "Analyzing a/b.py", "file": "a/b.py",
                 "lang": "python", "seen": 5, "total": 20}
    json.dumps(p)  # one JSON line


@pytest.mark.parametrize("seen,total", [(None, None), (3, None), (None, 9), (0, 0), (2, -1),
                                        ("x", 5)])
def test_no_counters_without_a_real_total(seen, total) -> None:
    p = wp.json_progress_payload(0.5, "m", "", "", seen=seen, total=total)
    assert "seen" not in p and "total" not in p


def test_fraction_is_bounded_and_garbage_is_zero() -> None:
    assert wp.json_progress_payload(1.7, "m", "", "")["progress"] == 1.0
    assert wp.json_progress_payload(-3, "m", "", "")["progress"] == 0.0
    assert wp.json_progress_payload("nope", "m", "", "")["progress"] == 0.0


def test_phase_is_present_only_when_named() -> None:
    assert "phase" not in wp.json_progress_payload(0.1, "m", "f", "go")
    p = wp.json_progress_payload(1.0, "Linking cross-references", "", "",
                                 phase=wp.PHASE_CROSS_REFERENCES)
    assert p["phase"] == "cross-references" and "seen" not in p


def test_the_stdout_emitter_prints_one_json_line_per_call() -> None:
    out = io.StringIO()
    emit = wp.stdout_emitter(out)
    emit(0.5, "Analyzing a.py", "a.py", "python", seen=1, total=2)
    emit(1.0, "Analyzed 2 files", "", "")
    lines = out.getvalue().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0]) == {"progress": 0.5, "message": "Analyzing a.py",
                                    "file": "a.py", "lang": "python", "seen": 1, "total": 2}
    assert json.loads(lines[1])["message"] == "Analyzed 2 files"


def test_the_analyzer_gets_the_emitter_it_asked_for(tmp_path) -> None:
    # Neither --json-progress nor a driver's file: no emitter, the analyzer
    # keeps its human-readable prints only.
    assert wp.build_emitter(json_progress=False, environ={}) is None

    out = io.StringIO()
    emit = wp.build_emitter(json_progress=True, environ={}, out=out)
    emit(0.0, "Analyzing a", "a", "go", seen=0, total=3)
    assert json.loads(out.getvalue())["total"] == 3

    # A detached walk: the file only, nothing on stdout.
    path = tmp_path / "p.json"
    emit = wp.build_emitter(json_progress=False, environ={wp.PROGRESS_FILE_ENV: str(path)})
    emit(0.0, "Analyzing a", "a", "go", seen=0, total=3)
    assert wp.read_progress(path)["total"] == 3

    # Both asked: both written.
    out = io.StringIO()
    path2 = tmp_path / "q.json"
    emit = wp.build_emitter(json_progress=True, out=out,
                            environ={wp.PROGRESS_FILE_ENV: str(path2)})
    emit(0.0, "Analyzing a", "a", "go", seen=1, total=3)
    assert json.loads(out.getvalue())["seen"] == 1 and wp.read_progress(path2)["seen"] == 1


def test_a_file_that_cannot_be_written_never_costs_the_stdout_line(tmp_path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    out = io.StringIO()
    emit = wp.build_emitter(json_progress=True, out=out,
                            environ={wp.PROGRESS_FILE_ENV: str(blocker / "sub" / "p.json")})
    emit(0.0, "Analyzing a", "a", "go", seen=0, total=3)
    assert json.loads(out.getvalue())["file"] == "a"


def test_emit_stage_names_the_stage_and_never_raises() -> None:
    wp.emit_stage(None, wp.PHASE_CROSS_REFERENCES)  # no emitter: nothing

    seen = []
    wp.emit_stage(lambda *a, **k: seen.append((a, k)), wp.PHASE_CROSS_REFERENCES)
    (args, kwargs), = seen
    # An emitter that reported no file: the stage starts an empty bar.
    assert args == (0.0, "Linking cross-references", "", "")
    assert kwargs == {"phase": "cross-references"}

    def boom(*a, **k):
        raise RuntimeError("emitter died")

    wp.emit_stage(boom, wp.PHASE_CROSS_REFERENCES)  # swallowed


def _lines(out: io.StringIO) -> list:
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_a_stage_line_keeps_the_files_fraction_and_is_never_complete() -> None:
    """The cross-reference pass runs AFTER the last file: its line must not
    carry 1.0 — a reader that draws the fraction would show a finished bar
    (and the extras notice "indexed") for the whole pass."""
    out = io.StringIO()
    emit = wp.build_emitter(json_progress=True, environ={}, out=out)
    emit(0.0, "Analyzing a", "a", "go", seen=0, total=4)
    emit(0.75, "Analyzing d", "d", "go", seen=3, total=4)
    wp.emit_stage(emit, wp.PHASE_CROSS_REFERENCES)
    emit(1.0, "Analyzed 4 files", "", "")
    files_a, files_d, stage, closing = _lines(out)
    assert stage["phase"] == "cross-references"
    assert stage["progress"] == files_d["progress"] == 0.75
    assert stage["message"] == "Linking cross-references"
    # Only the analyzer's closing line says "complete".
    assert closing["progress"] == 1.0 and "phase" not in closing


def test_a_stage_after_thousands_of_files_still_shows_less_than_a_full_bar() -> None:
    out = io.StringIO()
    emit = wp.build_emitter(json_progress=True, environ={}, out=out)
    emit(4999 / 5000, "Analyzing z", "z", "go", seen=4999, total=5000)
    wp.emit_stage(emit, wp.PHASE_CROSS_REFERENCES)
    stage = _lines(out)[-1]
    assert stage["progress"] == wp.STAGE_FRACTION_MAX < 1.0
    assert round(stage["progress"] * 100) < 100  # what the modals print


def test_a_stage_line_does_not_move_the_remembered_fraction() -> None:
    out = io.StringIO()
    emit = wp.build_emitter(json_progress=True, environ={}, out=out)
    emit(0.5, "Analyzing b", "b", "go", seen=1, total=2)
    wp.emit_stage(emit, wp.PHASE_CROSS_REFERENCES)
    wp.emit_stage(emit, "another-stage")
    assert [line["progress"] for line in _lines(out)] == [0.5, 0.5, 0.5]
    assert wp.stage_fraction(object()) == 0.0


def test_the_file_loop_passes_its_counters_and_the_xref_stage_is_named() -> None:
    src = _ANALYZER_PATH.read_text(encoding="utf-8")
    loop = src[src.index("for f in files:"):]
    call = loop[:loop.index("seen_files += 1")]
    assert "seen=seen_files" in call and "total=total_files" in call, (
        "the per-file progress emit must pass the walk's own counters")
    # The emitter comes from the one home, for --json-progress AND a detached walk.
    assert ("analyzer._progress_emitter = _walk_progress.build_emitter(\n"
            "            json_progress=args.json_progress)") in src
    # The stage line is emitted BEFORE the cross-reference pass starts, and not
    # only under --json-progress (a detached walk has no such flag).
    xref_emit = src.index("_walk_progress.emit_stage(")
    xref_call = src.index("ref_stats = analyzer.create_cross_references(")
    assert xref_emit < xref_call
    assert "args.json_progress" not in src[xref_emit:xref_call]


def test_the_launcher_reads_the_phase_name_the_analyzer_writes() -> None:
    rust = _RUST_READER.read_text(encoding="utf-8")
    m = re.search(r'pub const PHASE_CROSS_REFERENCES: &str = "([^"]+)";', rust)
    assert m, "analyzer_progress.rs must declare PHASE_CROSS_REFERENCES"
    assert m.group(1) == wp.PHASE_CROSS_REFERENCES
