# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 INJECT 1b + 2 — `structure callers --hook-format` against a
code graph that holds rows from MORE THAN ONE ROOT.

Every code row carries ``project_source`` (the root it was walked from: the
project's own folder, or an "extra code folder"). Field report, long
multi-lane session: about half of the pre-Bash CODE hits came from a
secondary indexed root (an old mirror), and generic leaf names
(``run``, ``say``, ``fin``) resolved to a crowd of same-named functions
from every root.

1b. Rows of the project's OWN repo are ranked above rows of an extra code
    folder BEFORE the ``HOOK_FORMAT_MAX_ROWS`` cut (unstamped legacy rows
    rank with the own repo — an absent stamp is not evidence of another
    root). Stable inside a rank.
2.  A BARE leaf-name match is emitted only when it is specific: the row
    sits in the ``--source-file`` the surface is about, or the leaf resolves
    to exactly ONE entity in the project's own repo. Pre-Bash only in
    v0.2.110; every injection surface since v0.2.113 (A-035). An exact
    ``full_name`` hit is a qualified match. The caller cap stays.

Driven hermetically: a fake Weaviate client + a fake ``Filter`` that
records the property and terms. The fake's ``ContainsAny`` read
emulates Weaviate's word tokenisation (fix round 1, review finding 2): a row
answers when its property's tokens are a SUPERSET of the value's — ``run``
matches ``mod.run`` AND ``mod.run_all`` — which is why a lookup that found
rows on the tokenized read need not have found the asked-for entity.
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "templates" / "scripts"

OWN = "/proj/app"
EXTRA = "/proj/mirror"

#: Weaviate ``word`` tokenisation, as the shared home defines it
#: (``vco_lib.weaviate_exact_match.word_tokens``): lowercase alphanumeric
#: runs, underscore included in the separators.
_WORD_TOKEN_RE = re.compile(r"[^\W_]+")


def _tokens(value) -> frozenset:
    return frozenset(_WORD_TOKEN_RE.findall(str(value or "").lower()))


@pytest.fixture(scope="module")
def qcg():
    for p in (str(SCRIPTS_DIR), str(REPO_ROOT / "claude_mcp_servers"), str(REPO_ROOT)):
        if p not in sys.path:
            sys.path.insert(0, p)
    return importlib.import_module("query_code_graph")


class _Row:
    def __init__(self, uuid: str, **props):
        self.uuid = uuid
        self.properties = props
        self.references = None


class _FakeFilter:
    prop = None
    value = None
    terms = None

    def __and__(self, other):
        return self

    @classmethod
    def by_property(cls, prop):
        f = _FakeFilter()
        f.prop = prop
        return f

    def contains_any(self, terms):
        self.terms = tuple(terms)
        return self

    def equal(self, value):
        self.value = value
        return self


class _FakeQuery:
    def __init__(self, coll):
        self._coll = coll

    def fetch_objects(self, filters=None, limit=10, return_references=None, **kwargs):
        f = filters if isinstance(filters, _FakeFilter) else None
        if f is not None and f.prop == "call_names":
            return SimpleNamespace(objects=[
                r for r in self._coll.callers
                if set(r.properties["call_names"]) & set(f.terms or ())])
        if f is not None and f.prop == "name":
            # the TOKENIZED read: a row answers when its name carries every
            # token of a term (a superset answers too)
            rows = [r for r in self._coll.target_rows
                    if any(_tokens(t) <= _tokens(r.properties.get("name"))
                           for t in f.terms or ())]
            return SimpleNamespace(objects=rows[:limit])
        return SimpleNamespace(objects=list(self._coll.target_rows))


class _FakeColl:
    def __init__(self, target_rows, callers):
        self.target_rows = target_rows
        self.callers = callers
        self.query = _FakeQuery(self)


class _FakeClient:
    def __init__(self, coll):
        self.collections = SimpleNamespace(get=lambda _name: coll)

    def close(self):
        pass


def _row(uid, full_name, name, file_path, source, line=1, language="python", **extra):
    props = dict(full_name=full_name, name=name, file_path=file_path,
                 start_line=line, language=language, chunk_num=0,
                 project_source=source, total_chunks=1)
    props.update(extra)
    return _Row(uid, **props)


def _drive(qcg, monkeypatch, target, target_rows, callers=(), **kw):
    monkeypatch.setattr(qcg, "Filter", _FakeFilter)
    q = qcg.CodeGraphQuery(project="App")
    q.client = _FakeClient(_FakeColl(target_rows, callers))
    out = q.hook_callers([target], **kw)[target]
    return [ln for ln in out.splitlines() if ln.startswith("CODE:")]


def _names(rows):
    return [r.split(" | ")[0][len("CODE: "):] for r in rows]


@pytest.fixture
def own_root(qcg, monkeypatch):
    """The project's own repo root, as the CLI resolves it."""
    monkeypatch.setattr(qcg, "_calling_project_root", lambda: OWN, raising=False)
    return OWN


# --- 1b: own-repo rows rank above extra-root rows ---------------------------

def test_rank_helper_is_pure_stable_and_leave_alone_without_a_root(qcg):
    rows = [
        _row("a", "x.a", "a", "a.py", OWN),
        _row("b", "y.b", "b", "b.py", EXTRA),
        _row("c", "z.c", "c", "c.py", ""),
        _row("d", "w.d", "d", "d.py", EXTRA),
    ]
    ranked = qcg.rank_target_rows_by_root(rows, qcg.own_source_forms(OWN))
    assert [r.uuid for r in ranked] == ["a", "c", "b", "d"]
    # no own root known (CLI cannot name the project) -> untouched
    assert qcg.rank_target_rows_by_root(rows, None) is not rows
    assert [r.uuid for r in qcg.rank_target_rows_by_root(rows, None)] == ["a", "b", "c", "d"]
    assert qcg.EXTRA_ROOT_ROW_RANK > 0


# --- 2: strict bare-name match for pre-Bash ---------------------------------

def test_strict_bare_name_keeps_only_the_row_in_the_named_source_file(
        qcg, own_root, monkeypatch):
    """`sed -n 425,475p tools/ingest.py` -> the file's first public symbol is
    `say`; the graph holds a same-named stranger in ANOTHER own-repo file
    and a crowd in the mirror. Only the row in the read file is emitted."""
    target = "say"
    rows = [
        _row("s1", "remote.say", "say", "tools/remote.py", OWN),
        _row("s2", "ingest.say", "say", "tools/ingest.py", OWN),
        _row("m1", "mirror.web.say", "say", "vendor/web.py", EXTRA),
    ]
    out = _drive(qcg, monkeypatch, target, rows,
                 source_file="tools/ingest.py")
    assert _names(out) == ["ingest.say"], out


def test_strict_bare_name_keeps_an_unambiguous_own_repo_leaf(qcg, own_root, monkeypatch):
    """`head -20 work/pool.py` -> `pool.med` is the ONLY entity of that name
    in the own repo (two chunk rows collapse to one entity)."""
    target = "med"
    rows = [
        _row("c0", "pool.med", "med", "work/pool.py", OWN, chunk_num=0),
        _row("c1", "pool.med", "med", "work/pool.py", OWN, chunk_num=1),
        _row("m0", "mirror.stats.med", "med", "vendor/stats.py", EXTRA),
    ]
    out = _drive(qcg, monkeypatch, target, rows)
    assert _names(out) == ["pool.med"], out


def test_strict_bare_name_drops_an_ambiguous_own_repo_leaf(qcg, own_root, monkeypatch):
    """`say` exists in two own-repo files and the command named no file that
    holds it -> the bare match is not specific -> nothing is injected."""
    target = "say"
    rows = [
        _row("s1", "remote.say", "say", "tools/remote.py", OWN),
        _row("s2", "ingest.say", "say", "tools/ingest.py", OWN),
    ]
    out = _drive(qcg, monkeypatch, target, rows)
    assert out == [], out


def test_strict_bare_name_drops_a_leaf_that_lives_only_in_an_extra_root(
        qcg, own_root, monkeypatch):
    target = "run"
    rows = [_row(f"m{i}", f"mirror.mod{i}.run", "run", f"vendor/m{i}.py", EXTRA)
            for i in range(3)]
    out = _drive(qcg, monkeypatch, target, rows)
    assert out == [], out


def test_strict_bare_name_leaves_an_exact_full_name_hit_alone(qcg, own_root, monkeypatch):
    """A qualified match (the exact full_name) is not a bare-name match:
    `remote.say` resolves exactly even though other `say` rows exist."""
    target = "remote.say"
    rows = [
        _row("s1", "remote.say", "say", "tools/remote.py", OWN),
        _row("s2", "ingest.say", "say", "tools/ingest.py", OWN),
    ]
    out = _drive(qcg, monkeypatch, target, rows)
    assert _names(out) == ["remote.say"], out


# --- fix round 1 (review finding 2): a token-superset sibling is never the target ---

def test_strict_first_pass_drops_a_token_superset_sibling(qcg, own_root, monkeypatch):
    """RED pre-fix: no `run` exists, the graph holds `mod.run_all`. The
    tokenized `full_name` read answered with it, the answer was non-empty, so
    the strict filter never ran and `run_all`'s callers were injected."""
    rows = [_row("r1", "mod.run_all", "run_all", "src/mod.py", OWN)]
    out = _drive(qcg, monkeypatch, "run", rows)
    assert out == [], out


def test_strict_resolves_run_to_the_real_run_not_run_all(qcg, own_root, monkeypatch):
    """`run` exists as `app.worker.run` and a `mod.run_all` sits beside it:
    only the real `run` is emitted."""
    rows = [
        _row("r1", "mod.run_all", "run_all", "src/mod.py", OWN),
        _row("w1", "app.worker.run", "run", "src/worker.py", OWN),
    ]
    out = _drive(qcg, monkeypatch, "run", rows)
    assert _names(out) == ["app.worker.run"], out


def test_strict_admits_the_separator_equivalent_qualified_name(qcg, own_root, monkeypatch):
    """`mod::run` (a Rust-style spelling) names `mod.run`: that row is the
    target; the `mod.run_all` sibling the tokenized read also returned is
    not."""
    rows = [
        _row("r1", "mod.run_all", "run_all", "src/mod.rs", OWN),
        _row("r2", "mod.run", "run", "src/mod.rs", OWN),
    ]
    out = _drive(qcg, monkeypatch, "mod::run", rows)
    assert _names(out) == ["mod.run"], out
    # ... and spelled the way the graph stores it
    out = _drive(qcg, monkeypatch, "mod.run", rows)
    assert _names(out) == ["mod.run"], out


def test_strict_identity_rows_helper_is_pure(qcg):
    """The first-pass identity filter, driven directly (no client)."""
    keep = qcg.strict_identity_rows
    bare = _row("b", "run", "run", "run.py", OWN)
    run = _row("r2", "mod.run", "run", "src/mod.rs", OWN)
    run_all = _row("r1", "mod.run_all", "run_all", "src/mod.rs", OWN)
    other = _row("w1", "app.worker.run", "run", "src/worker.py", OWN)
    # a bare target: only the bare full_name is that identity
    assert keep([bare, run, run_all, other], "run") == [bare]
    assert keep([run, run_all, other], "run") == []
    # a qualified target: itself, in either separator spelling, nothing longer
    assert keep([run, run_all, other], "mod::run") == [run]
    assert keep([run, run_all, other], "mod.run") == [run]
    # ... not a shorter qualifier chain, not a longer leaf
    assert keep([other, run_all], "app.worker") == []
    assert keep([run, run_all], "app.worker.run") == []
    assert keep([], "run") == []


# --- fix round 1 (review finding 3): the named source file is one exact file ---

_ROOT_INGEST = _row("g0", "ingest.fetch", "fetch", "ingest.py", OWN)
_TOOLS_INGEST = _row("g1", "tools.ingest.fetch", "fetch", "tools/ingest.py", OWN)
_CORE_FETCH = _row("g2", "core.fetch", "fetch", "core.py", OWN)


def test_strict_source_file_does_not_admit_a_same_named_file_by_suffix(qcg):
    """RED pre-fix: the leaf `fetch` lives in the root-level `ingest.py`, in
    `core.py` and in `tools/ingest.py`; the command names
    `/proj/app/tools/ingest.py`. The root-level row's path is a
    whole-segment SUFFIX of the named file — which the tolerant path
    identity accepts by design — so it was emitted as "in the named file"
    ahead of the real one."""
    strict = qcg.strict_bare_name_rows
    forms = qcg.own_source_forms(OWN)
    absolute = f"{OWN}/tools/ingest.py"
    assert strict([_ROOT_INGEST, _CORE_FETCH, _TOOLS_INGEST], absolute, forms) == [_TOOLS_INGEST]
    # without the row the named file really holds, the suffix twin must not
    # stand in: two own-repo entities are left -> nothing
    assert strict([_ROOT_INGEST, _CORE_FETCH], absolute, forms) == []
    # the mirror's same-named tools file is still not the own repo's
    twin = _row("m9", "mirror.tools.ingest.fetch", "fetch", "tools/ingest.py", EXTRA)
    assert strict([twin, _TOOLS_INGEST], absolute, forms) == [_TOOLS_INGEST]
    # a repo-relative --source-file: normalised, exact
    assert strict([_ROOT_INGEST, _CORE_FETCH], "tools/ingest.py", forms) == []
    assert strict([_ROOT_INGEST, _CORE_FETCH, _TOOLS_INGEST], "./tools/ingest.py", forms) == [_TOOLS_INGEST]
    # no row in the named file -> the leaf rule decides (here: ambiguous)
    assert strict([_ROOT_INGEST, _TOOLS_INGEST], "src/other.py", forms) == []


def test_strict_source_file_folds_windows_separators_and_case(qcg, monkeypatch):
    """A Windows graph: the stamp spelled in another drive-letter case, the
    row paths in backslashes, the named file absolute."""
    monkeypatch.setattr(qcg, "_CASEFOLD_PROJECT_SOURCES", True, raising=False)
    strict = qcg.strict_bare_name_rows
    root = _row("g0", "ingest.fetch", "fetch", "ingest.py", "c:/proj/app")
    core = _row("g2", "core.fetch", "fetch", "core.py", "c:/proj/app")
    tools = _row("g1", "tools.ingest.fetch", "fetch", r"tools\ingest.py", "c:/proj/app")
    absolute = r"C:\PROJ\APP\tools\ingest.py"
    assert strict([root, core, tools], absolute, None) == [tools]
    assert strict([root, core], absolute, None) == []
    assert strict([root, core, tools], r"tools\ingest.py", None) == [tools]
    # off Windows the same two spellings are two names
    monkeypatch.setattr(qcg, "_CASEFOLD_PROJECT_SOURCES", False, raising=False)
    assert strict([root, core, tools], absolute, None) == []
    assert strict([root, core, tools], r"tools\ingest.py", None) == [tools]


def test_strict_source_file_cannot_resolve_an_unstamped_row_against_an_absolute_name(qcg):
    """A legacy row without a `project_source` stamp cannot be placed under
    an absolute --source-file: it is not "in the named file", and the leaf
    rule decides instead (one own-repo entity -> specific; two -> nothing)."""
    strict = qcg.strict_bare_name_rows
    forms = qcg.own_source_forms(OWN)
    legacy = _row("l0", "ingest.fetch", "fetch", "ingest.py", "")
    other = _row("l1", "tools.ingest.fetch", "fetch", "tools/ingest.py", "")
    assert strict([legacy], f"{OWN}/tools/ingest.py", forms) == [legacy]
    assert strict([legacy, other], f"{OWN}/tools/ingest.py", forms) == []


def test_strict_source_file_is_one_file_end_to_end(qcg, own_root, monkeypatch):
    """RED pre-fix: `sed -n 425,475p /proj/app/tools/ingest.py` -> the leaf
    `fetch` exists in the root-level `ingest.py` too, and BOTH rows were
    emitted as "in the named source file"."""
    rows = [_row("g0", "ingest.fetch", "fetch", "ingest.py", OWN),
            _row("g1", "tools.ingest.fetch", "fetch", "tools/ingest.py", OWN)]
    out = _drive(qcg, monkeypatch, "fetch", rows,
                 source_file=f"{OWN}/tools/ingest.py")
    assert _names(out) == ["tools.ingest.fetch"], out


def test_strict_bare_name_keeps_the_caller_cap_and_truncation_marker(
        qcg, own_root, monkeypatch):
    target = "med"
    rows = [_row("c0", "pool.med", "med", "work/pool.py", OWN)]
    callers = [_Row(f"k{i}", full_name=f"pool.caller_{i}", name=f"caller_{i}",
                    file_path=f"work/c{i}.py", start_line=10, chunk_num=0,
                    call_names=["med"],
                    project_source=OWN) for i in range(8)]
    out = _drive(qcg, monkeypatch, target, rows, callers)
    assert len(out) == 1, out
    items = out[0].split(" | ")[3]
    assert items.startswith("callers: "), out
    assert items.count("@") == qcg.HOOK_FORMAT_MAX_ITEMS, out
    assert "(+3)" in items, out


def test_strict_bare_name_helper_is_pure(qcg):
    """The strict filter, driven directly (no client)."""
    strict = qcg.strict_bare_name_rows
    forms = qcg.own_source_forms(OWN)
    remote = _row("s1", "remote.say", "say", "tools/remote.py", OWN)
    ingest = _row("s2", "ingest.say", "say", "tools/ingest.py", OWN)
    mirror = _row("m1", "mirror.web.say", "say", "vendor/web.py", EXTRA)

    # the named source file decides, whoever else carries the leaf
    assert strict([remote, ingest, mirror], "tools/ingest.py", forms) == [ingest]
    # an ABSOLUTE --source-file names the same repo-relative row
    assert strict([remote, ingest], f"{OWN}/tools/ingest.py", forms) == [ingest]
    # a mirror row with the SAME repo-relative path loses to the own-repo row
    twin = _row("m9", "mirror.ingest.say", "say", "tools/ingest.py", EXTRA)
    assert strict([twin, ingest], "tools/ingest.py", forms) == [ingest]
    # no row in the named file: one own-repo entity -> specific
    assert strict([ingest, mirror], "src/other.py", forms) == [ingest]
    # ... two own-repo entities -> not specific
    assert strict([remote, ingest], "", forms) == []
    # ... only extra-root rows -> nothing for the pre-Bash surface
    assert strict([mirror], "", forms) == []
    # an unstamped row counts with the own repo (leave-alone convention)
    legacy = _row("l0", "tools.cli.say", "say", "tools/cli.py", "")
    assert strict([legacy, mirror], "", forms) == [legacy]
    # own root unknown: the entity count falls back to every stamped row
    assert strict([ingest, mirror], "", None) == []
    assert strict([ingest], "", None) == [ingest]


# --- the router ------------------------------------------------------------

@pytest.fixture(scope="module")
def router():
    for p in (str(REPO_ROOT / "claude_mcp_servers" / "scripts"), str(REPO_ROOT)):
        if p not in sys.path:
            sys.path.insert(0, p)
    import hook_context_router as r  # noqa: PLC0415  # pyright: ignore[reportMissingImports]

    return r


def test_router_bash_plan_names_the_source_file(router, tmp_path: Path):
    """`sed -n 1,40p tools/ingest.py` (READ, no command-word symbol) -> the
    target-file fallback names the file's first public symbol -> the CG leg
    is invoked with that file as --source-file."""
    target = tmp_path / "ingest.py"
    target.write_text("def say(msg):\n    return msg\n", encoding="utf-8")
    plan = router._bash_plan({"tool_input": {"command": f"sed -n 1,40p {target.as_posix()}"}},
                             str(tmp_path))
    # an absolute target passes through the classifier as written
    assert plan.cg_symbols == [("say", target.as_posix())], plan.cg_symbols
    argv = router._cg_argv(*plan.cg_symbols[0], router.cg_policy(plan.cg_profile),
                           ["say"])
    assert "--source-file" in argv and target.as_posix() in argv, argv
