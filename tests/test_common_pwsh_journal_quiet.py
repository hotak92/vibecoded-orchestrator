# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.102 (W4-F defect B): the shared pwsh journal-silencing flags.

On Linux, PowerShell 7's syslog provider writes every compiled
scriptblock to the system journal — the WHOLE ``.ps1`` source per entry.
The parity tests' pwsh invocations flooded ~30k journal entries in one
day (2026-10-08 measurement, see ``tests/common/pwsh.py``). The fix is
one shared helper: every test-side pwsh argv starts with
``*PWSH_BASE_FLAGS`` (``-SettingsFile <session-local config with
LogLevel=Error> -NoProfile`` on POSIX; ``["-NoProfile"]`` on Windows,
where Windows PowerShell 5.1 has no ``-SettingsFile`` and no syslog).

These tests pin (a) the helper's shape and settings-file content, (b)
that a real pwsh accepts the flags, and (c) a ratchet: NO test file may
hand-write the ``"-NoProfile"`` argv literal anymore — every pwsh
invocation must go through the helper, so a future test cannot silently
reintroduce the journal flood.
"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS, _SETTINGS_FILE, base_flags_for

TESTS_DIR = Path(__file__).resolve().parent


def test_base_flags_end_with_no_profile_and_carry_settings_on_posix():
    assert PWSH_BASE_FLAGS[-1] == "-NoProfile"
    resolved = shutil.which("pwsh") or shutil.which("powershell")
    if sys.platform == "win32" or (resolved and not Path(resolved).name.startswith("pwsh")):
        # Windows PowerShell 5.1 (the win32 escape, or the POSIX
        # `powershell` fallback binary) has no -SettingsFile and no syslog
        # to silence — it must not receive the flag.
        assert PWSH_BASE_FLAGS == ["-NoProfile"]
    else:
        assert PWSH_BASE_FLAGS[:2] == ["-SettingsFile", str(_SETTINGS_FILE)]


def test_settings_file_silences_operational_channel():
    if sys.platform == "win32":
        pytest.skip("no settings file on win32")
    body = json.loads(_SETTINGS_FILE.read_text(encoding="ascii"))
    # The scriptblock dumps are logged at Warning; LogLevel Error is the
    # lowest level that suppresses them while keeping genuine errors.
    assert body == {"LogLevel": "Error"}


@pytest.mark.skipif(
    shutil.which("pwsh") is None and shutil.which("powershell") is None,
    reason="pwsh/powershell required",
)
def test_pwsh_accepts_the_base_flags():
    exe = shutil.which("pwsh") or shutil.which("powershell")
    assert exe is not None  # narrow for pyright (skipif above guarantees it)
    if Path(exe).name.startswith("powershell") and sys.platform != "win32":
        pytest.skip("POSIX 'powershell' binary predates -SettingsFile")
    proc = subprocess.run(
        [exe, *PWSH_BASE_FLAGS, "-NonInteractive", "-Command", "1+1"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "2"


def test_base_flags_for_a_pre7_powershell_omits_settings_file():
    """W4-F review F2: the POSIX ``powershell`` fallback binary (Windows
    PowerShell 5.1's binary name / any pre-7 build) has NO ``-SettingsFile``
    switch — the helper must not hand it the flag, or the migrated tests
    fail at argv parse on that exotic host where they passed before."""
    flags = base_flags_for("/usr/bin/powershell")
    assert "-SettingsFile" not in flags, (
        "a pre-7 `powershell` binary cannot parse -SettingsFile"
    )
    assert flags == ["-NoProfile"]
    # pwsh (POSIX) keeps the journal-suppression fragment; win32 keeps the
    # no-op shape for every binary
    pwsh_flags = base_flags_for("/usr/bin/pwsh")
    assert pwsh_flags[-1] == "-NoProfile"
    if sys.platform != "win32":
        assert "-SettingsFile" in pwsh_flags


def test_module_flags_follow_the_resolved_binary(monkeypatch):
    """W4-F review F2: ``PWSH_BASE_FLAGS`` must be a function of the binary
    the migrated tests resolve (``pwsh`` first, POSIX ``powershell``
    second). Reloaded with only a ``powershell`` on PATH, the module-level
    flags must drop ``-SettingsFile`` (pre-fix they carried it
    unconditionally on POSIX — RED on the pre-fix helper)."""
    import importlib

    from tests.common import pwsh as pwsh_mod

    monkeypatch.setattr(
        pwsh_mod.shutil,
        "which",
        lambda name: "/usr/bin/powershell" if name == "powershell" else None,
    )
    try:
        reloaded = importlib.reload(pwsh_mod)
        assert "-SettingsFile" not in reloaded.PWSH_BASE_FLAGS, (
            "the POSIX powershell fallback must not receive -SettingsFile"
        )
        assert reloaded.PWSH_BASE_FLAGS == ["-NoProfile"]
    finally:
        monkeypatch.undo()
        importlib.reload(pwsh_mod)


def test_no_test_hand_writes_the_noprofile_literal():
    """Ratchet: every test-side pwsh SPAWN argv must go through PWSH_BASE_FLAGS.

    A bare ``"-NoProfile"`` literal in an argv list handed to ``subprocess``
    is how the journal flood came back — the helper is the only home for the
    suppression flags, so the literal must not reappear in a spawn there.

    The scan is AST-based and looks ONLY at spawn argv (a list literal passed
    to ``subprocess.run``/``Popen``/... or assigned to a name that is), NOT at
    every occurrence of the text: a hook TEMPLATE fixture (``"args":
    ["-NoProfile", ...]``) or a prose comment is the shipped product under
    test, not a test-side invocation, and cannot open the journal. Scanning
    raw lines flagged those false positives (v0.2.110 HOOKEXEC uses exec-form
    fixtures) while a real hand-written spawn is what the ratchet must stop.
    """
    spawn_attrs = {"run", "Popen", "call", "check_call",
                   "check_output", "system"}
    literal = "-NoProfile"

    def _has_literal(node: ast.AST) -> bool:
        return (
            isinstance(node, (ast.List, ast.Tuple))
            and any(isinstance(e, ast.Constant) and e.value == literal
                    for e in node.elts)
        )

    def _is_spawn(node: ast.Call) -> bool:
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else None)
        return name in spawn_attrs

    offenders: list[str] = []
    for py in sorted(TESTS_DIR.rglob("*.py")):
        if py == Path(__file__).resolve():
            continue
        if py.relative_to(TESTS_DIR.parent).as_posix() == "tests/common/pwsh.py":
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        except SyntaxError:  # a broken file is another test's failure
            continue
        # Names assigned a bare list literal that carries "-NoProfile" — the
        # "build argv, then spawn it" shape the line scan used to catch.
        named: dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and _has_literal(node.value):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        named[target.id] = node.lineno
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not _is_spawn(node):
                continue
            args = [*node.args, *(kw.value for kw in node.keywords)]
            for arg in args:
                if _has_literal(arg) or (
                        isinstance(arg, ast.Name) and arg.id in named):
                    offenders.append(
                        f"{py.relative_to(TESTS_DIR.parent)}:{node.lineno}: "
                        f"spawn argv carries a literal {literal!r}")
    assert not offenders, (
        "test-side pwsh spawn argv must use *PWSH_BASE_FLAGS (journal-silencing), "
        "not a bare \"-NoProfile\" literal:\n" + "\n".join(offenders)
    )
