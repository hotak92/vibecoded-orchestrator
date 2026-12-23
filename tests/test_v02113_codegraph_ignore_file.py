# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 - ``.vcoignore``: what a project's code graph leaves out.

The matcher, the one decision behind every walk and row check, and what a run
does when the file changed: real analyzer walks over an in-memory store.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_v02102_codegraph_source_scope import (  # noqa: F401 — fixtures
    _analyzer, _rewire, amod as amod, no_embed as no_embed)
from tests.test_v02105_codegraph_head_catchup import (  # noqa: F401 — fixture
    A, _drive, _no_real_reconcile as _no_real_reconcile, _Recorder)
from vco_lib import codegraph_ignore_file as ign
from vco_lib import codegraph_parsers, codegraph_resync, inner_repos
from vco_lib.codegraph_row_classify import classify_row, ignore_dirs, path_is_ignored
from vco_lib.codegraph_source_filter import exclusion_reason

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = ignore_dirs(index_dot_claude=False)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct-state"))
    ign._CACHE.clear()
    ign._SAID.clear()
    monkeypatch.setattr(ign, "_RECHECK_S", 0.0)


def _kept(text: str, *paths: str) -> list:
    rules = ign.IgnoreRules(ign.parse(text))
    return [p for p in paths if exclusion_reason(tuple(p.split("/")), DEFAULTS, rules) is None]


def _write(root: Path, *rels: str, body: str = "") -> None:
    for rel in rels:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        name = "f_" + rel.replace("/", "_").replace(".", "_").replace("-", "_")
        p.write_text(body or f"def {name}():\n    return 1\n", encoding="utf-8")


def _git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-C", str(root), *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


# ── the syntax ──────────────────────────────────────────────────────────────


def test_the_syntax_agrees_with_git(tmp_path: Path) -> None:
    """Every pattern form, one at a time, against ``git check-ignore``."""
    paths = ["a.py", "src/a.py", "src/deep/a.py", "src/a.pyc", "lib/x/src/a.py", "docs/a b.py",
             "work/x.json", "work/a/b/x.json", "a[1].py", "#a.py", "!a.py", "src/b1.py", "src/b2.py"]
    _git(tmp_path.parent, "init", "-q", str(tmp_path))
    patterns = ["*.py", "/a.py", "a.py", "src", "src/", "/src/", "src/*.py", "src/**", "**/src/", "src/**/a.py",
                "work/**/*.json", "**/deep/*", "docs/a b.py", "a\\[1\\].py", "a[[]1].py", "\\#a.py", "\\!a.py",
                "src/b[12].py", "src/b[!1].py", "src/b?.py", "*", "*.py ", "# a.py", "deep/a.py", "**", "a.py/",
                "src/b[1-2].py", "[", "src/[a-", "/*/a.py", "x**y", "s**c/a.py"]
    for pattern in patterns:
        (tmp_path / ".gitignore").write_text(pattern + "\n", encoding="utf-8")
        out = subprocess.run(["git", "-C", str(tmp_path), "check-ignore", "--no-index", "-z", "--stdin"],
                             input="\0".join(paths), capture_output=True, text=True).stdout
        rules = ign.IgnoreRules(ign.parse(pattern + "\n"))
        ours = {p for p in paths if rules.decide(tuple(p.split("/")))[0] is not None}
        assert ours == {p for p in out.split("\0") if p}, pattern


def test_keep_some_data_folders_and_drop_the_rest() -> None:
    text = "work/**/*.json\n!work/lab/dist/\n!work/lab/catalog.json\n!work/lab/envelopes_a/\n"
    assert _kept(text, "work/a.json", "work/lab/b.json", "work/lab/dist/c.json", "work/lab/dist/x/d.json",
                 "work/lab/catalog.json", "work/lab/envelopes_a/e.json", "work/lab/run.py", "conf/f.json") == [
        "work/lab/dist/c.json", "work/lab/dist/x/d.json", "work/lab/catalog.json",
        "work/lab/envelopes_a/e.json", "work/lab/run.py", "conf/f.json"]


def test_drop_vendored_folders_and_bundles() -> None:
    text = "/mirror/tools/python/\n/mirror/src/lib/core/{x}/\n/mirror/src/lib/core/eig3/\nlegacy/\nfullcal*.js\n"
    assert _kept(text, "mirror/tools/python/os.py", "mirror/tools/own.py", "mirror/src/lib/core/eig3/m.h",
                 "mirror/src/lib/core/core/a.cpp", "app/legacy/js/face.js", "web/fullcalendar.js", "web/a.js") == [
        "mirror/tools/own.py", "mirror/src/lib/core/core/a.cpp", "web/a.js"]


def test_the_last_line_that_matches_wins() -> None:
    assert _kept("gen/\n!gen/keep/\n", "gen/a.py", "gen/keep/a.py") == ["gen/keep/a.py"]
    assert _kept("!gen/keep/\ngen/\n", "gen/a.py", "gen/keep/a.py") == []


def test_a_default_folder_can_be_brought_back_without_what_is_vendored_in_it() -> None:
    paths = ("vendor/ours/a.py", "vendor/theirs/a.py", "vendor/ours/node_modules/x.js", "tools/bin/run.py")
    assert _kept("", *paths) == []
    assert _kept("!vendor/ours/\n!bin/\n", *paths) == ["vendor/ours/a.py", "tools/bin/run.py"]


def test_some_folders_can_never_be_brought_back() -> None:
    assert _kept("!**\n!.claude/\n", ".git/hooks/a.py", ".claude/state/x/a.py", ".claude/worktrees/w/a.py",
                 "app.vco-lanes/l/a.py", ".claude/mine/a.py") == [".claude/mine/a.py"]


def test_a_default_file_name_is_brought_back_only_by_its_own_line() -> None:
    skip = (".min.js",)

    def why(text: str) -> object:
        return exclusion_reason(("dist", "a.min.js"), DEFAULTS, ign.IgnoreRules(ign.parse(text)), skip)

    assert why("!dist/\n") == "generated/bundled file name"
    assert why("!dist/a.min.js\n") is None


@pytest.mark.parametrize("folder", ["third_party", "vendor", "node_modules", "bower_components", "Pods",
                                    "vcpkg_installed", "ThirdParty"])
def test_vendored_code_is_left_out_by_default(folder: str) -> None:
    assert _kept("", f"src/{folder}/a.py") == []


# ── a file that cannot be used ──────────────────────────────────────────────


@pytest.mark.parametrize("content, why", [
    (b"\xff\xfe\x00bad", "not UTF-8"), (b"*\n", "leaves out every file"), (b"/**\n", "leaves out every file"),
    (b"a\0b\n", "not a text file"), (b"x" * (ign.MAX_BYTES + 1), "larger than"),
    (b"a\n" * (ign.MAX_RULES + 1), "more than"), (None, "not a regular file")])
def test_a_broken_file_keeps_the_last_applied_rules(
        content: "bytes | None", why: str, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    root = tmp_path / "p"
    root.mkdir()
    ign._record(root, "Proj", "gen/")
    if content is None:
        (root / ".vcoignore").mkdir()
    else:
        (root / ".vcoignore").write_bytes(content)
    rules = ign.rules_for(root)
    assert why in rules.problem and rules.text == "gen/"
    assert not ign.change_pending(root, "Proj")
    ign.rules_for(root)
    assert capsys.readouterr().err.count("is not used") == 1


def test_an_unreadable_file_keeps_the_last_applied_rules(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ign._record(tmp_path, "Proj", "gen/")
    (tmp_path / ".vcoignore").write_text("other/\n", encoding="utf-8")
    real = Path.open

    def denied(self: Path, *a, **kw):
        if self.name == ".vcoignore":
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "open", denied)
    assert ign.rules_for(tmp_path).text == "gen/" and "cannot be read" in ign.rules_for(tmp_path).problem


# ── one decision for every reader ───────────────────────────────────────────


def test_rows_listing_parsers_and_lanes_ask_the_same_rules(amod, tmp_path: Path) -> None:  # noqa: F811
    root = tmp_path / "p"
    _write(root, "src/a.py", "gen/b.py", "vendor/ours/c.rs", "vendor/x/d.go")
    (root / ".vcoignore").write_text("gen/\n!vendor/ours/\n", encoding="utf-8")
    listed = {p.relative_to(root).as_posix() for p in amod.list_files_for_reconcile(root, index_dot_claude=False)}
    assert listed == {"src/a.py", "vendor/ours/c.rs"}
    for rel in ("src/a.py", "gen/b.py", "vendor/ours/c.rs", "vendor/x/d.go"):
        assert path_is_ignored(rel, root=root) == (rel not in listed)
        verdict = classify_row({"file_path": rel, "project_source": root.as_posix(), "embed_revision": 1},
                               None, current_revision=1, primary_sources={root.as_posix()})
        assert (verdict == "purgeable") == (rel not in listed)
    assert codegraph_parsers.scan_project(root)[0] == {"python", "rust"}
    for rel in ("gen/r1", "vendor/ours/r2", "src/r3"):
        (root / rel).mkdir()
        _git(root / rel, "init", "-q")
        _git(root / rel, "commit", "-q", "--allow-empty", "-m", "x")
    assert {p.name for p in inner_repos.find_inner_repos(root)} == {"r2", "r3"}


def test_the_parser_cache_notices_a_changed_file(tmp_path: Path) -> None:
    _write(tmp_path / "p", "src/a.py", "gen/b.rs")
    state: dict = {"projects": {}}
    assert codegraph_parsers.project_languages(tmp_path / "p", state) == ["python", "rust"]
    ignore = tmp_path / "p" / ".vcoignore"
    ignore.write_text("", encoding="utf-8")
    codegraph_parsers.project_languages(tmp_path / "p", state)
    ignore.write_text("gen/\n", encoding="utf-8")  # no folder changes
    assert codegraph_parsers.project_languages(tmp_path / "p", state) == ["python"]


def test_the_ignored_row_purge_spares_what_was_brought_back(tmp_path: Path) -> None:
    from tests.test_v02102_codegraph_source_scope import _Coll

    mine, extra = tmp_path / "p", tmp_path / "x"
    mine.mkdir()
    extra.mkdir()
    (mine / ".vcoignore").write_text("!vendor/ours/\n", encoding="utf-8")
    coll = _Coll("Proj_CodeFunction")
    coll.rows = {
        "1": {"file_path": "vendor/ours/a.py", "project_source": mine.as_posix()},
        "2": {"file_path": "vendor/ours/a.py", "project_source": extra.as_posix()},
        "3": {"file_path": "vendor/ours/a.py", "project_source": ""},
        "4": {"file_path": "vendor/b.py", "project_source": mine.as_posix()},
    }
    client = SimpleNamespace(collections=SimpleNamespace(
        exists=lambda n: n == coll.name, get=lambda n: coll))
    report = codegraph_resync.prune_ignored_rows_report("Proj", client=client, repo_root=str(mine))
    assert report["complete"] and sorted(coll.rows) == ["1", "3"]


# ── a changed file, through real walks ──────────────────────────────────────


def _files(a) -> set:
    return {p["path"] for p in a.modules_collection.rows.values()}


def _again(amod_, old):
    ign._CACHE.clear()
    a = _analyzer(amod_)
    _rewire(a, old)
    for c in (a.modules_collection, a.functions_collection):
        c.writes.clear()
    return a


@pytest.mark.parametrize("incremental", [True, False], ids=["incremental", "full"])
def test_the_next_walk_applies_a_changed_file_and_leaves_the_rest(
        incremental: bool, amod, no_embed, tmp_path: Path) -> None:  # noqa: F811
    root = (tmp_path / "p").resolve()
    _write(root, "src/a.py", "gen/b.py", "vendor/ours/c.py")
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "add", "-A", "-f")
    _git(root, "commit", "-q", "-m", "all of it is committed")
    head = _git(root, "rev-parse", "HEAD")
    a = _analyzer(amod)
    a.analyze_repository(root)
    assert _files(a) == {"src/a.py", "gen/b.py"}

    (root / ".vcoignore").write_text("gen/\n!vendor/ours/\n", encoding="utf-8")
    b = _again(amod, a)
    kw: dict = {"incremental": True, "since_commit": head} if incremental else {}
    assert ign.change_pending(root, "W6Proj")
    b.analyze_repository(root, **kw)
    assert _files(b) == {"src/a.py", "vendor/ours/c.py"}
    assert {p["file_path"] for p in b.functions_collection.rows.values()} == _files(b)
    written = {b.functions_collection.rows[u]["file_path"] for u in b.functions_collection.writes}
    assert written == {"vendor/ours/c.py"}, "the unchanged files are not embedded again"
    assert not ign.change_pending(root, "W6Proj")

    (root / ".vcoignore").unlink()
    c = _again(amod, b)
    c.analyze_repository(root, **kw)
    assert _files(c) == {"src/a.py", "gen/b.py"}


def test_a_file_that_breaks_changes_nothing(amod, no_embed, tmp_path: Path) -> None:  # noqa: F811
    root = (tmp_path / "p").resolve()
    _write(root, "src/a.py", "gen/b.py")
    (root / ".vcoignore").write_text("gen/\n", encoding="utf-8")
    a = _analyzer(amod)
    a.analyze_repository(root)
    for broken in (b"\xff\xfe", b"*\n"):
        (root / ".vcoignore").write_bytes(broken)
        b = _again(amod, a)
        b.analyze_repository(root)
        assert _files(b) == {"src/a.py"} and b.functions_collection.deleted == []


def test_rules_that_leave_no_indexed_file_do_not_empty_the_graph(amod, no_embed, tmp_path: Path) -> None:  # noqa: F811
    root = (tmp_path / "p").resolve()
    _write(root, "src/a.py", "src/b.py")
    a = _analyzer(amod)
    a.analyze_repository(root)
    (root / ".vcoignore").write_text("*.py\n", encoding="utf-8")
    b = _again(amod, a)
    stats = b.analyze_repository(root)
    assert _files(b) == {"src/a.py", "src/b.py"}
    assert list(stats["path_reconcile_outcomes"].values()) == ["zero_listing"]


def test_an_extra_folder_follows_its_own_file(amod, no_embed, tmp_path: Path) -> None:  # noqa: F811
    root, extra = (tmp_path / "p").resolve(), (tmp_path / "x").resolve()
    _write(root, "gen/a.py", "src/a.py")
    _write(extra, "gen/b.py", "src/b.py")
    a = _analyzer(amod)
    a.analyze_repository(root, extra_paths=[extra])
    (extra / ".vcoignore").write_text("gen/\n", encoding="utf-8")
    b = _again(amod, a)
    b.analyze_repository(root, extra_paths=[extra])
    assert _files(b) == {"gen/a.py", "src/a.py", "src/b.py"}


def test_a_scoped_run_never_adds_an_ignored_file(amod, no_embed, tmp_path: Path) -> None:  # noqa: F811
    root = (tmp_path / "p").resolve()
    _write(root, "gen/a.py", "vendor/ours/b.py")
    (root / ".vcoignore").write_text("gen/\n!vendor/ours/\n", encoding="utf-8")
    batch = tmp_path / "list.txt"
    batch.write_text(f"{root / 'gen/a.py'}\n{root / 'vendor/ours/b.py'}\n", encoding="utf-8")
    a = _analyzer(amod)
    a.analyze_repository(root, only_files_from=batch)
    assert _files(a) == {"vendor/ours/b.py"}


# ── who starts that walk ────────────────────────────────────────────────────


def test_catchup_walks_when_only_the_ignore_file_changed(tmp_path: Path) -> None:
    rec = _Recorder(A, [], recorded=A)
    out, _lines, root = _drive(tmp_path, rec, create_files=["src/a.py"])
    assert out == "up_to_date" and rec.runs == []
    (root / ".vcoignore").write_text("gen/\n", encoding="utf-8")
    out, lines, _ = _drive(tmp_path, rec)
    assert out == "recorded"
    assert "--incremental" in rec.runs[0]["argv"] and A in rec.runs[0]["argv"]
    # The fake analyzer applied nothing: asked again, and it backs off.
    for _ in range(4):
        out, lines, _ = _drive(tmp_path, rec)
    assert out == "backoff" and len(rec.runs) == 3
    # Applied: back to nothing to do.
    ign._record(root, "Acme", "gen/")
    assert _drive(tmp_path, rec)[0] == "up_to_date"


def test_catchup_says_a_broken_file_is_not_used(tmp_path: Path) -> None:
    rec = _Recorder(A, [], recorded=A)
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".vcoignore").write_bytes(b"\xff")
    out, lines, _ = _drive(tmp_path, rec)
    assert out == "up_to_date" and rec.runs == []
    assert any(".vcoignore" in ln and "not UTF-8" in ln for ln in lines)


def test_extras_refresh_walks_a_folder_whose_ignore_file_changed(tmp_path: Path) -> None:
    from vco_lib import codegraph_extras_refresh as cer

    extra, project = tmp_path / "x", tmp_path / "p"
    _write(extra, "a.py")
    project.mkdir()
    runs: list = []
    cfg = SimpleNamespace(project_id="pid", code_graph_collection_prefix="P", code_graph_extra_paths=(
        SimpleNamespace(path=str(extra), enabled=True, last_indexed_commit=A),))
    deps = cer.Deps(
        resolve=lambda _r: cfg, git_head=lambda _p: A, record=lambda *_a: (True, "recorded"),
        run_analyzer=lambda _py, _an, argv, _t: runs.append(argv) or cer.AnalyzerResult(True, "ok", 1, 1),
        purge=lambda *_a: {"counts": {}, "failures": 0}, reconcile=lambda *_a: None)

    def refresh() -> str:
        return cer.refresh_extras(str(project), "/x/a.py", "/x/py", tmp_path / "state", lambda _l: None,
                                  deps=deps, min_interval=0)[str(extra)]

    (tmp_path / "state").mkdir()
    assert refresh() == "up_to_date"
    (extra / ".vcoignore").write_text("gen/\n", encoding="utf-8")
    assert refresh() == "recorded" and "--incremental" in runs[0]


# ── what the launcher shows ─────────────────────────────────────────────────


def test_status_counts_against_the_defaults(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    root = tmp_path / "p"
    _write(root, "src/a.py", "gen/b.py", "gen/sub/c.json", "gen/notes.txt", "vendor/ours/d.py", "vendor/e.py")
    assert ign.status(root)["present"] is False
    (root / ".vcoignore").write_text("gen/\n!vendor/ours/\n", encoding="utf-8")
    assert ign._main(["status", "--root", str(root)]) == 0
    got = json.loads(capsys.readouterr().out)
    fixture = json.loads((REPO_ROOT / "tests/fixtures/codegraph_ignore_file_status.json").read_text())
    assert got == {**fixture, "path": str(root / ".vcoignore")}
    assert ign.status(root, budget_s=-1)["complete"] is False
