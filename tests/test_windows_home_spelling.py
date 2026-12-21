# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Test hygiene (v0.2.112): a test fakes ``$HOME`` through ONE door.

On POSIX ``Path.home()`` reads ``$HOME``. On Windows it does not —
``ntpath.expanduser`` reads ``USERPROFILE`` — so a test that fakes ``$HOME``
was resolving the developer's REAL profile there, where the suite's
audit-hook tripwires refuse the write and red the test.

The one answer is the autouse fixture ``_home_follows_home_on_windows`` in
``tests/conftest.py``: for the duration of every test, the Windows home
resolver consults ``$HOME`` first. No test asks for it, so no test can be
"without it" — except by stubbing the resolver ITSELF
(``monkeypatch.setattr(Path, "home", ...)``), which bypasses the fixture and
re-creates the per-symbol bet it replaced. That shape is refused here for
every test file outside the frozen list of the ones that predate the fixture.

This file pins three things, each with its own failure:

1. the fixture's resolver does what it claims (unit, runs on every OS);
2. the fixture is installed for every test (structure, so removing
   ``autouse=True`` fails even on POSIX, where the behaviour is native);
3. no test file outside ``_GRANDFATHERED_RESOLVER_STUBS`` stubs
   ``Path.home`` / ``os.path.expanduser`` itself.
"""

from __future__ import annotations

import ast
import inspect
import os
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _suite_conftest():
    """The already-imported ``tests/conftest.py`` module (never a 2nd copy)."""
    wanted = (TESTS_DIR / "conftest.py").resolve()
    for mod in list(sys.modules.values()):
        path = getattr(mod, "__file__", None)
        if path and Path(path).resolve() == wanted:
            return mod
    raise AssertionError(f"tests/conftest.py is not loaded ({wanted})")


# ── 1. the resolver ─────────────────────────────────────────────────────────


def test_the_resolver_puts_a_set_home_first(monkeypatch, tmp_path):
    conftest = _suite_conftest()
    resolve = conftest._expanduser_following_home
    monkeypatch.setenv("HOME", str(tmp_path))
    sep = os.sep
    assert resolve("~") == str(tmp_path)
    assert resolve("~" + sep + ".vct") == str(tmp_path) + sep + ".vct"
    assert resolve("~/" + ".vct") == str(tmp_path) + "/" + ".vct"
    assert resolve("~\\" + ".vct") == str(tmp_path) + "\\" + ".vct"


def test_the_resolver_leaves_everything_else_to_the_platform(monkeypatch, tmp_path):
    conftest = _suite_conftest()
    resolve = conftest._expanduser_following_home
    platform = conftest._real_expanduser
    monkeypatch.setenv("HOME", str(tmp_path))
    absolute = str(tmp_path / "keep")
    assert resolve(absolute) == platform(absolute) == absolute
    # `~otheruser` is a different account, not the faked home.
    assert resolve("~nobody-vct-home-spelling") == platform("~nobody-vct-home-spelling")
    # With HOME unset the platform resolver answers, unchanged.
    monkeypatch.delenv("HOME", raising=False)
    assert resolve("~") == platform("~")


def test_a_faked_home_steers_path_home_and_expanduser(monkeypatch, tmp_path):
    """The behaviour every faking test relies on, on the OS it runs on.

    Native on POSIX; on Windows true only while the autouse fixture is
    installed — which it is for this test like for any other.
    """
    before = Path.home()
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Path.home() == tmp_path
    assert Path("~").joinpath(".vct").expanduser() == tmp_path / ".vct"
    assert os.path.expanduser("~") == str(tmp_path)
    assert Path(str(tmp_path / "plain")).expanduser() == tmp_path / "plain"
    monkeypatch.delenv("HOME", raising=False)
    assert Path.home() == before


# ── 2. the fixture is installed for every test ──────────────────────────────

FIXTURE_NAME = "_home_follows_home_on_windows"


def _fixture_def(name: str):
    """`(node, decorator call)` of conftest's fixture `name` — a function with
    a `pytest.fixture(...)` decorator — or None."""
    tree = ast.parse((TESTS_DIR / "conftest.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name != name:
            continue
        for deco in node.decorator_list:
            # `@pytest.fixture(...)` is a Call; a bare `@pytest.fixture` is the
            # attribute itself (no parentheses, no arguments).
            target = ast.unparse(deco.func if isinstance(deco, ast.Call) else deco)
            if target in ("pytest.fixture", "fixture"):
                return node, deco
    return None


def test_the_home_fixture_is_autouse():
    """Read from the source, not from the live function: pytest registers the
    WRAPPED fixture and leaves the module attribute pointing at the plain
    function, which carries no marker to inspect."""
    found = _fixture_def(FIXTURE_NAME)
    assert found is not None, (
        f"`{FIXTURE_NAME}` is no longer a pytest fixture in tests/conftest.py"
    )
    deco = found[1]
    keywords = {kw.arg: kw.value for kw in deco.keywords} if isinstance(deco, ast.Call) else {}
    autouse = keywords.get("autouse")
    assert isinstance(autouse, ast.Constant) and autouse.value is True, (
        f"`{FIXTURE_NAME}` must be `@pytest.fixture(autouse=True)`: a test that "
        "fakes `$HOME` does not ask for it, so an opt-in fixture leaves every "
        "such test on the real profile on Windows"
    )


def test_the_home_fixture_installs_the_one_resolver_on_windows_only():
    source = inspect.getsource(getattr(_suite_conftest(), FIXTURE_NAME))
    assert "os.name != \"nt\"" in source, (
        "the fixture must stand aside off Windows: posixpath already reads $HOME"
    )
    assert "os.path.expanduser = _expanduser_following_home" in source, (
        "the fixture must install `_expanduser_following_home` on "
        "`os.path.expanduser` — the one function behind Path.home(), "
        "Path.expanduser() and os.path.expanduser"
    )
    assert source.count("yield") == 2 and "finally:" in source, (
        "the platform resolver must be restored in a `finally`, or a failing "
        "test leaks the patch into the rest of the session"
    )


def test_the_guarded_real_roots_predate_the_patch():
    """The tripwires' "real" roots must be the REAL profile, not a faked home:
    they are captured at import, before any fixture can run."""
    tree = ast.parse((TESTS_DIR / "conftest.py").read_text(encoding="utf-8"))
    assigned = {
        target.id: node.lineno
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    patch_line = assigned["_real_expanduser"]
    for name in ("_REAL_VCT_ROOT", "_REAL_CLAUDE_DIR", "_REAL_CLAUDE_JSON"):
        assert assigned[name] < patch_line, (
            f"`{name}` is now assigned after the home patch was defined; the "
            "roots the tripwires guard must be fixed at import, in module body"
        )


# ── 3. no test stubs the home resolver itself ───────────────────────────────

# Shapes that replace the home resolver for a test instead of faking `$HOME`.
# Each is the per-symbol bet the autouse fixture replaces: it covers the ONE
# call site its author had in mind, and every other `Path.home()` reader in
# the same test keeps answering with the real profile.
_RESOLVER_STUB = re.compile(
    r"""(?x)
    setattr\(\s*(?:pathlib\.)?Path\s*,\s*["']home["']          # setattr(Path, "home", …)
    | setattr\(\s*os\.path\s*,\s*["']expanduser["']            # setattr(os.path, "expanduser", …)
    | (?:patch|mock\.patch)(?:\.object)?\(\s*(?:
            ["'](?:pathlib\.|os\.)?(?:Path\.home|expanduser)["']   # patch("Path.home")
          | (?:pathlib\.)?Path\s*,\s*["']home["']              # patch.object(Path, "home", …)
          | os\.path\s*,\s*["']expanduser["'] )
    | (?:Path\s*\.\s*home|os\.path\.expanduser)\s*=(?!=)       # Path.home = …
    """
)

# Test files that stubbed the resolver BEFORE the fixture existed. A file is
# removed from this list when its stub is rewritten as a faked `$HOME`
# (which the fixture honours on every OS); never added to.
_GRANDFATHERED_RESOLVER_STUBS: frozenset[str] = frozenset({
    "test_v02103_uninstall_state.py",
    "test_install_storage_prompt.py",
    "test_check_global_lean_ctx_hooks.py",
    "test_materialize_boot_service.py",
    "test_repair_systemd_unit.py",
    "test_claude_session_dir_monitor.py",
})


def _blank(match: re.Match[str]) -> str:
    """The matched prose as same-length blanks: line numbers survive."""
    return re.sub(r"[^\n]", " ", match.group(0))


def _resolver_stubs(text: str) -> list[int]:
    """Line numbers of resolver stubs in `text`.

    Prose is blanked IN PLACE — same length, same line numbers — so a hit
    still points at the line it came from: full-line comments, then
    docstrings (and any other triple-quoted block).
    """
    code = re.sub(r"(?m)^[ \t]*#.*$", _blank, text)
    code = re.sub(r'(?s)""".*?"""|\'\'\'.*?\'\'\'', _blank, code)
    return [text.count("\n", 0, m.start()) + 1 for m in _RESOLVER_STUB.finditer(code)]


def _test_files() -> list[Path]:
    """Every test module under `tests/`, except this lint (it names its own
    needles)."""
    return sorted(
        p
        for p in TESTS_DIR.rglob("*.py")
        if p.name.startswith("test_")
        and "__pycache__" not in p.parts
        and p.resolve() != Path(__file__).resolve()
    )


def test_no_test_file_outside_the_frozen_list_stubs_the_home_resolver():
    files = _test_files()
    assert len(files) > 400, f"expected the whole tests/ tree, found {len(files)}"
    offenders = {}
    for path in files:
        if path.name in _GRANDFATHERED_RESOLVER_STUBS:
            continue
        lines = _resolver_stubs(path.read_text(encoding="utf-8"))
        if lines:
            offenders[f"{path.relative_to(REPO_ROOT).as_posix()}"] = lines
    assert not offenders, (
        "these test files replace the home resolver themselves "
        "(Path.home / os.path.expanduser). Fake `$HOME` instead — "
        "`monkeypatch.setenv(\"HOME\", str(tmp_path))` — and the autouse "
        "fixture `_home_follows_home_on_windows` makes Path.home() follow it "
        "on Windows as it already does on POSIX:\n  "
        + "\n  ".join(
            f"{name}:{line}"
            for name, lines in sorted(offenders.items())
            for line in lines
        )
    )


def test_every_grandfathered_file_still_stubs_the_resolver():
    """A ratchet that only grows is not a ratchet: an entry whose stub is gone
    is removed from the list."""
    stale = sorted(
        name
        for name in _GRANDFATHERED_RESOLVER_STUBS
        if not (TESTS_DIR / name).is_file()
        or not _resolver_stubs((TESTS_DIR / name).read_text(encoding="utf-8"))
    )
    assert not stale, (
        f"these files no longer stub the home resolver — delete them from "
        f"`_GRANDFATHERED_RESOLVER_STUBS`: {stale}"
    )


@pytest.mark.parametrize(
    ("planted", "reported"),
    [
        ('monkeypatch.setattr(Path, "home", classmethod(lambda cls: h))', True),
        ('monkeypatch.setattr(pathlib.Path, "home", lambda: fake)', True),
        ('monkeypatch.setattr(os.path, "expanduser", lambda p: str(fake))', True),
        ('with patch("pathlib.Path.home", return_value=fake):', True),
        ('with patch.object(Path, "home", return_value=fake):', True),
        ('os.path.expanduser = lambda p: str(fake)', True),
        ('monkeypatch.setenv("HOME", str(tmp_path))', False),
        ('env = {**os.environ, "HOME": str(tmp_path)}', False),
        ('monkeypatch.setattr(Path, "exists", lambda self: True)', False),
        ('monkeypatch.setattr(install, "Path", FakePath)', False),
        ('"""patch("Path.home") named in a docstring"""', False),
        ('# monkeypatch.setattr(Path, "home", classmethod(lambda cls: h))', False),
    ],
)
def test_the_stub_scan_matches_the_stub_shapes_only(planted, reported):
    assert bool(_resolver_stubs("def t():\n    " + planted + "\n")) is reported


def test_the_stub_scan_reports_the_line_number():
    text = "import os\n\n\ndef t(fake):\n    monkeypatch.setattr(Path, \"home\", lambda: fake)\n"
    assert _resolver_stubs(text) == [5]


def test_this_file_is_not_in_the_frozen_list():
    assert Path(__file__).name not in _GRANDFATHERED_RESOLVER_STUBS
