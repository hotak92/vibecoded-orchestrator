"""Live progress of a DETACHED code-graph walk (launcher audit #2).

The driver names a progress file to the analyzer (an environment variable),
the analyzer's per-file emitter keeps it current (throttled), and the driver
relays it to the hub's ``…/codegraph-builds/progress`` route while the
analyzer runs. All of it is best-effort: these tests pin both the reporting
and the fact that no failure in it can reach the walk.
"""
from __future__ import annotations

import json
import os
import urllib.error
from pathlib import Path

import pytest

from vco_lib import codegraph_resync as cr
from vco_lib import codegraph_walk_progress as wp

_REPO_ROOT = Path(__file__).parent.parent
_ANALYZER = _REPO_ROOT / "templates" / "scripts" / "analyze_code_graph.py"


# --- the file -----------------------------------------------------------------


def test_payload_carries_real_counters_or_none() -> None:
    p = wp.progress_payload(5, 20, file="a.py", lang="python", message="Analyzing  a.py",
                            pid=7, now=100.0)
    assert p == {"at": 100.0, "total": 20, "seen": 5, "file": "a.py", "lang": "python",
                 "message": "Analyzing a.py", "pid": 7}
    for seen, total in [(None, None), (3, 0), (3, None), ("x", 4)]:
        q = wp.progress_payload(seen, total, now=1.0)
        assert "seen" not in q and "total" not in q
    assert wp.progress_payload(99, 10, now=1.0)["seen"] == 10  # never past the total


def test_write_read_round_trip_is_atomic_and_age_bounded(tmp_path) -> None:
    path = wp.progress_path(tmp_path)
    assert path == tmp_path / ".claude" / "state" / "codegraph-walk-progress.json"
    assert wp.read_progress(path) is None  # absent
    assert wp.write_progress(path, wp.progress_payload(1, 2, now=1000.0))
    assert not list(path.parent.glob("*.tmp"))
    assert wp.read_progress(path, now=1010.0)["seen"] == 1
    assert wp.read_progress(path, now=1000.0 + wp.STALE_AFTER_S + 1) is None  # stale
    assert wp.read_progress(path, max_age_s=None, now=9e9)["total"] == 2
    path.write_text("not json", encoding="utf-8")
    assert wp.read_progress(path) is None
    path.write_text("[1]", encoding="utf-8")
    assert wp.read_progress(path) is None
    wp.clear_progress(path)
    wp.clear_progress(path)  # absent: no error
    assert not path.exists()


def test_write_failure_is_reported_not_raised(tmp_path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    assert wp.write_progress(blocker / "sub" / "p.json", {"at": 1.0}) is False


def test_describe_gives_the_two_lines_and_a_bar_only_with_a_total() -> None:
    assert wp.describe(None) is None
    d = wp.describe({"at": 1, "seen": 1120, "total": 3310, "message": "Analyzing a.py"})
    assert d == {"line1": "code graph: 1,120 / 3,310 files", "line2": "Analyzing a.py",
                 "done": 1120, "total": 3310}
    d = wp.describe({"at": 1, "message": "Analyzing a.py"})
    assert d["line1"] == "code graph: analysing files" and "total" not in d
    d = wp.describe({"at": 1, "seen": 10, "total": 10, "phase": "cross-references",
                     "message": "Linking cross-references"})
    assert d["line1"] == "code graph: linking cross-references" and "total" not in d


# --- the analyzer's emitter ----------------------------------------------------


def test_the_writer_is_throttled_but_never_drops_a_stage_change(tmp_path) -> None:
    now = [0.0]
    path = tmp_path / "p.json"
    w = wp.ThrottledWriter(path, interval_s=2.0, clock=lambda: now[0], pid=42)
    w(0.0, "Analyzing a", "a", "python", seen=0, total=10)
    assert wp.read_progress(path)["seen"] == 0
    now[0] = 1.0
    w(0.1, "Analyzing b", "b", "python", seen=1, total=10)
    assert wp.read_progress(path)["seen"] == 0, "inside the interval: not rewritten"
    now[0] = 2.5
    w(0.2, "Analyzing c", "c", "python", seen=2, total=10)
    data = wp.read_progress(path)
    assert (data["seen"], data["file"], data["pid"]) == (2, "c", 42)
    now[0] = 2.6  # inside the interval again, but the stage changed
    w(1.0, "Linking cross-references", "", "", phase="cross-references")
    data = wp.read_progress(path)
    assert data["phase"] == "cross-references"
    assert (data["seen"], data["total"]) == (10, 10), "every dispatched file is done"


def test_the_file_emitter_exists_only_when_the_driver_asked(tmp_path) -> None:
    assert wp.emitter_from_env({}) is None
    assert wp.emitter_from_env({wp.PROGRESS_FILE_ENV: "  "}) is None
    w = wp.emitter_from_env({wp.PROGRESS_FILE_ENV: str(tmp_path / "x.json")})
    assert isinstance(w, wp.ThrottledWriter) and w.path == tmp_path / "x.json"


def test_the_analyzer_installs_the_file_emitter_and_names_the_xref_stage_for_it() -> None:
    src = _ANALYZER.read_text(encoding="utf-8")
    assert "from vco_lib import codegraph_walk_progress as _walk_progress" in src
    assert "_walk_progress.build_emitter(" in src
    # The stage line is not gated on --json-progress: a detached walk (no
    # --json-progress) must name it too.
    xref = src[src.index("_guards.walk_tally_mark_xref()"):
               src.index("ref_stats = analyzer.create_cross_references(")]
    assert "_walk_progress.emit_stage(" in xref
    assert "args.json_progress" not in xref


# --- the relay -----------------------------------------------------------------


def test_hub_payload_needs_a_real_counter() -> None:
    assert wp.hub_payload({"at": 1, "message": "m"}, pid=5, repo_root="/r") is None
    body = wp.hub_payload({"at": 1, "seen": 3, "total": 9, "message": "Analyzing x",
                           "phase": "cross-references"}, pid=5, repo_root="/r")
    assert body == {"pid": 5, "files_seen": 3, "files_total": 9, "detail": "Analyzing x",
                    "phase": "cross-references", "repo_root": "/r"}


def test_relay_posts_only_what_changed(tmp_path) -> None:
    path = tmp_path / "p.json"
    posts = []
    relay = wp.HubRelay(path, post=posts.append, pid=11, repo_root=tmp_path)
    assert relay.relay_once() is False  # no file yet
    wp.write_progress(path, wp.progress_payload(1, 5, message="Analyzing a"))
    assert relay.relay_once() is True
    assert relay.relay_once() is False  # unchanged
    wp.write_progress(path, wp.progress_payload(2, 5, message="Analyzing b"))
    assert relay.relay_once() is True
    assert [p["files_seen"] for p in posts] == [1, 2]
    assert posts[0]["pid"] == 11 and posts[0]["files_total"] == 5


@pytest.mark.parametrize("code", [404, 409])
def test_relay_gives_up_on_a_hub_that_cannot_take_it(tmp_path, code) -> None:
    path = tmp_path / "p.json"
    calls = []

    def post(body):
        calls.append(body)
        raise urllib.error.HTTPError("http://x", code, "no", {}, None)

    relay = wp.HubRelay(path, post=post, pid=1)
    wp.write_progress(path, wp.progress_payload(1, 5))
    assert relay.relay_once() is False
    wp.write_progress(path, wp.progress_payload(2, 5))
    assert relay.relay_once() is False
    assert len(calls) == 1, "asked once, then never again"


def test_relay_keeps_trying_after_a_transient_failure(tmp_path) -> None:
    path = tmp_path / "p.json"
    outcomes = [OSError("hub down"), None]
    posts = []

    def post(body):
        posts.append(body)
        out = outcomes.pop(0)
        if out is not None:
            raise out

    relay = wp.HubRelay(path, post=post, pid=1)
    wp.write_progress(path, wp.progress_payload(1, 5))
    assert relay.relay_once() is False
    assert relay.relay_once() is True  # same document, re-sent: it never arrived
    assert len(posts) == 2


def test_relay_context_clears_leftovers_and_cleans_up(tmp_path) -> None:
    path = tmp_path / "p.json"
    wp.write_progress(path, wp.progress_payload(9, 9))  # a previous walk's file
    with wp.HubRelay(path, post=lambda b: None, pid=1, interval_s=3600):
        assert not path.exists()
        wp.write_progress(path, wp.progress_payload(1, 5))
    assert not path.exists()


# --- the driver's end ------------------------------------------------------------


def test_the_driver_channel_names_the_file_to_the_child_and_restores(tmp_path, monkeypatch) -> None:
    monkeypatch.delitem(os.environ, wp.PROGRESS_FILE_ENV, raising=False)
    with cr._walk_progress_channel("Proj", tmp_path):
        assert os.environ[wp.PROGRESS_FILE_ENV] == str(wp.progress_path(tmp_path))
    assert wp.PROGRESS_FILE_ENV not in os.environ
    monkeypatch.setitem(os.environ, wp.PROGRESS_FILE_ENV, "previous")
    with cr._walk_progress_channel("Proj", tmp_path):
        pass
    assert os.environ[wp.PROGRESS_FILE_ENV] == "previous"


def test_the_driver_channel_posts_to_the_progress_subpath(tmp_path, monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(
        cr, "_hub_post_codegraph_build",
        lambda name, payload, path_suffix="": seen.append((name, payload, path_suffix)))
    ch = cr._walk_progress_channel("Proj", tmp_path)
    with ch:
        wp.write_progress(wp.progress_path(tmp_path),
                          wp.progress_payload(4, 8, message="Analyzing z"))
        assert ch._relay.relay_once() is True
    name, payload, suffix = seen[0]
    assert (name, suffix) == ("Proj", "/progress")
    assert payload["pid"] == os.getpid()
    assert (payload["files_seen"], payload["files_total"]) == (4, 8)
    assert payload["repo_root"] == str(tmp_path)


def test_a_broken_channel_never_reaches_the_walk(tmp_path, monkeypatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("no relay")

    monkeypatch.setattr(wp, "HubRelay", boom)
    monkeypatch.delitem(os.environ, wp.PROGRESS_FILE_ENV, raising=False)
    ran = []
    with cr._walk_progress_channel("Proj", tmp_path):
        ran.append(True)  # the analyzer run
    assert ran == [True]
    assert wp.PROGRESS_FILE_ENV not in os.environ


def test_the_driver_wraps_its_analyzer_run_in_the_channel() -> None:
    src = Path(cr.__file__).read_text(encoding="utf-8")
    assert ("with walk_claim(project_name), _walk_progress_channel(project_name, repo_root):\n"
            "            rc = subprocess.run(argv, cwd=str(repo_root)).returncode") in src


def test_progress_document_is_json() -> None:
    json.dumps(wp.progress_payload(1, 2, file="a", lang="b", phase="c", message="d", pid=1))
