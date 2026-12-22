"""The analyzer's ``--json-progress`` lines carry REAL file counters.

The launcher's code-graph build shows "Code graph: n / N files" with a bar
(launcher audit #1). A bar is drawn only from a real total, so the per-file
line must carry ``seen`` / ``total`` themselves — the ``progress`` fraction
alone cannot give them back. These tests pin:

* the payload builder (bounded fraction, counters only when both are real,
  ``phase`` only when named);
* that the per-file loop passes its own counters, and that the stage after the
  last file (cross-references) is named — at the source level, because running
  ``analyze_repository`` / ``main()`` needs a live Weaviate;
* that the phase name the launcher reads is the one the analyzer writes.
"""
from __future__ import annotations

import importlib.util
import json
import re
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).parent.parent
_ANALYZER_PATH = _REPO_ROOT / "templates" / "scripts" / "analyze_code_graph.py"
_RUST_READER = (_REPO_ROOT / "launcher" / "src-tauri" / "vct-launcher-core" / "src"
                / "analyzer_progress.rs")


@pytest.fixture(scope="module")
def am() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("_json_progress_analyzer", str(_ANALYZER_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except SystemExit:
        pytest.fail("weaviate-client not installed — required dep missing in CI env")
    return mod


def test_per_file_line_carries_the_real_counters(am) -> None:
    p = am.json_progress_payload(0.25, "Analyzing a/b.py", "a/b.py", "python", seen=5, total=20)
    assert p == {"progress": 0.25, "message": "Analyzing a/b.py", "file": "a/b.py",
                 "lang": "python", "seen": 5, "total": 20}
    json.dumps(p)  # one JSON line


@pytest.mark.parametrize("seen,total", [(None, None), (3, None), (None, 9), (0, 0), (2, -1),
                                        ("x", 5)])
def test_no_counters_without_a_real_total(am, seen, total) -> None:
    p = am.json_progress_payload(0.5, "m", "", "", seen=seen, total=total)
    assert "seen" not in p and "total" not in p


def test_fraction_is_bounded_and_garbage_is_zero(am) -> None:
    assert am.json_progress_payload(1.7, "m", "", "")["progress"] == 1.0
    assert am.json_progress_payload(-3, "m", "", "")["progress"] == 0.0
    assert am.json_progress_payload("nope", "m", "", "")["progress"] == 0.0


def test_phase_is_present_only_when_named(am) -> None:
    assert "phase" not in am.json_progress_payload(0.1, "m", "f", "go")
    p = am.json_progress_payload(1.0, "Linking cross-references", "", "",
                                 phase=am.JSON_PROGRESS_PHASE_XREF)
    assert p["phase"] == "cross-references" and "seen" not in p


def test_the_file_loop_passes_its_counters_and_the_xref_stage_is_named() -> None:
    src = _ANALYZER_PATH.read_text(encoding="utf-8")
    loop = src[src.index("for f in files:"):]
    call = loop[:loop.index("seen_files += 1")]
    assert "seen=seen_files" in call and "total=total_files" in call, (
        "the per-file --json-progress emit must pass the walk's own counters")
    # The stage line is emitted BEFORE the cross-reference pass starts.
    xref_emit = src.index("phase=JSON_PROGRESS_PHASE_XREF")
    xref_call = src.index("ref_stats = analyzer.create_cross_references(")
    assert xref_emit < xref_call


def test_the_launcher_reads_the_phase_name_the_analyzer_writes(am) -> None:
    rust = _RUST_READER.read_text(encoding="utf-8")
    m = re.search(r'pub const PHASE_CROSS_REFERENCES: &str = "([^"]+)";', rust)
    assert m, "analyzer_progress.rs must declare PHASE_CROSS_REFERENCES"
    assert m.group(1) == am.JSON_PROGRESS_PHASE_XREF
