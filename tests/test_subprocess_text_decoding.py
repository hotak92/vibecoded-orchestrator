# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Subprocess text reads must not inherit the Windows ANSI code page."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.common.child_env import child_env
from vco_lib import console_text

REPO = Path(__file__).resolve().parents[1]
#: The keyword arguments that switch a subprocess read to text mode.
_TEXT_MODE_KEYWORDS = {"text", "universal_newlines"}

#: Subprocess-shaped callee names. They do NOT mark a text-mode read (any
#: ``alias = subprocess.Popen`` rebinding hides them): a literal ``True``
#: for a text-mode keyword is flagged on every call, whatever its callee.
#: They only widen the string form, because ``text="..."`` is an ordinary
#: string parameter of unrelated APIs (``RenderResult(text="")``).
_SUBPROCESS_FUNCTIONS = {
    "run",
    "Popen",
    "check_output",
    "check_call",
    "call",
    "_run",
    "runner",
    "_run_logged",
}


def _utf8_child(payload: bytes) -> list[str]:
    return [
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))",
        payload.hex(),
    ]


def _run_with_payload(payload: bytes, **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.run(
        _utf8_child(payload),
        capture_output=True,
        **kwargs,
    )


def test_shared_kwargs_decode_utf8_that_cp1252_rejects() -> None:
    expected = "✓ → ⚠ Ѝ"
    proc = _run_with_payload(
        expected.encode("utf-8"), **console_text.subprocess_text_kwargs()
    )
    assert proc.stdout == expected


def test_shared_kwargs_replace_a_non_utf8_third_party_byte() -> None:
    proc = _run_with_payload(b"tool output: \xff", **console_text.subprocess_text_kwargs())
    assert proc.stdout == "tool output: �"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_bare_text_mode_still_demonstrates_the_cp1252_failure() -> None:
    """POSIX raises. Windows reads the pipe on a thread, so the error ends that
    thread and the caller gets no output at all: worse, and silent."""
    payload = "✓ → ⚠ Ѝ".encode("utf-8")
    if sys.platform == "win32":
        assert not _run_with_payload(payload, text=True, encoding="cp1252").stdout
        return
    with pytest.raises(UnicodeDecodeError):
        _run_with_payload(payload, text=True, encoding="cp1252")


def _function_names(function: ast.expr) -> set[str]:
    if isinstance(function, ast.Attribute):
        return {function.attr}
    if isinstance(function, ast.Name):
        return {function.id}
    if isinstance(function, ast.BoolOp):
        return set().union(*(_function_names(value) for value in function.values))
    return set()


def _is_text_mode(call: ast.Call) -> bool:
    """A literal text-mode switch on *call*: ``text=True`` /
    ``universal_newlines=True`` on ANY call; a string literal for either,
    only through a subprocess-shaped name (see ``_SUBPROCESS_FUNCTIONS``)."""
    subprocess_shaped = bool(_function_names(call.func) & _SUBPROCESS_FUNCTIONS)
    for keyword in call.keywords:
        if keyword.arg not in _TEXT_MODE_KEYWORDS:
            continue
        if not isinstance(keyword.value, ast.Constant):
            continue
        value = keyword.value.value
        if value is True or (subprocess_shaped and isinstance(value, str)):
            return True
    return False


def _uses_shared_kwargs(call: ast.Call) -> bool:
    return any(
        keyword.arg is None
        and isinstance(keyword.value, ast.Call)
        and {"subprocess_text_kwargs", "_text_kwargs"}
        & _function_names(keyword.value.func)
        for keyword in call.keywords
    )


#: Windows system tools that write a pipe in the OEM code page.
_OEM_READERS = {"claude_mcp_servers/model_router/fileperms.py"}


def _shipped_python() -> list[Path]:
    """install.py, vco_lib and every other Python file VCO ships or runs."""
    roots = ("vco_lib", "templates", "claude_mcp_servers", "VCThelpers", "scripts",
             "migrations", ".github/scripts")
    return [REPO / "install.py",
            *sorted(p for root in roots for p in (REPO / root).rglob("*.py")
                    if ".venv" not in p.parts)]


def _has_safe_decoding(call: ast.Call, *, oem: bool = False) -> bool:
    """The explicit ``encoding="utf-8"`` + ``errors="replace"`` pair, as
    literals on the call. (A call through ``**subprocess_text_kwargs()``
    carries no text-mode literal at all, so it never needs this.)"""
    keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
    encoding = keywords.get("encoding")
    errors = keywords.get("errors")
    return bool(
        isinstance(encoding, ast.Constant)
        and encoding.value == ("oem" if oem else "utf-8")
        and isinstance(errors, ast.Constant)
        and errors.value == "replace"
    )


def test_the_shared_kwargs_are_never_mixed_with_the_keys_they_set() -> None:
    """``subprocess_text_kwargs()`` sets ``text``, ``encoding`` and ``errors``.
    Spelling any of the three next to it is a ``TypeError: subprocess.run()
    got multiple values for keyword argument`` at CALL time — nothing imports
    or lints it away. A sweep that adds the helper beside an existing
    ``errors="replace"`` produces exactly that (v0.2.112: the native model
    server's own runner crashed install step 2c on macOS and Windows in CI
    while every unit test stayed green).

    MUTATION: add ``errors="replace"`` beside a ``**_text_kwargs()`` call —
    red.
    """
    offenders: list[str] = []
    for path in [REPO / "install.py", *sorted((REPO / "vco_lib").rglob("*.py"))]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _uses_shared_kwargs(node)):
                continue
            duplicated = sorted(
                {keyword.arg for keyword in node.keywords if keyword.arg}
                & {"text", "universal_newlines", "encoding", "errors"}
            )
            if duplicated:
                offenders.append(
                    f"{path.relative_to(REPO)}:{node.lineno} {duplicated}")
    assert not offenders, (
        "console_text.subprocess_text_kwargs() already sets text, encoding and "
        f"errors; remove the duplicates: {offenders}"
    )


def test_the_native_server_runner_still_runs_a_command() -> None:
    """The runner every native-model-server step goes through (install step
    2c provisions the runtime through it). With the shared kwargs mixed with
    their own ``errors`` it raised ``TypeError`` on the first call.

    MUTATION: put ``errors="replace"`` back beside ``**_text_kwargs()`` in
    ``vco_lib/local_model_server/native.py::default_run`` — red.
    """
    from vco_lib.local_model_server import native

    returncode, output = native.default_run(
        [sys.executable, "-c", "import sys; sys.stdout.write('ok')"], timeout=60)
    assert returncode == 0, output
    assert output == "ok"


def test_shipped_python_has_no_locale_decoded_subprocess_reads() -> None:
    """Any call in :func:`_shipped_python` carrying a literal text-mode keyword
    must carry the explicit UTF-8/replace pair, WHATEVER it is called
    through: ``subprocess.run(...)``, ``_run(...)``, ``alias = Popen`` —
    the callee's name proves nothing, the keyword does.

    MUTATION: add ``_spawn = subprocess.Popen`` and a call
    ``_spawn(["true"], capture_output=True, text=True)`` anywhere in
    install.py — red (the pre-rewrite ratchet, keyed on callee names,
    stayed green on exactly that).

    MUTATION: drop ``errors="replace"`` from a literal-pair call — red.
    ``text="..."`` (a string) counts only through a subprocess-shaped
    name: it is a plain string parameter elsewhere (``RenderResult(text="")``
    in ``vco_lib/rewire.py``), and flagging it on every call is a false
    positive.
    """
    offenders: list[str] = []
    for path in _shipped_python():
        rel = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _is_text_mode(node)
                and not _has_safe_decoding(node, oem=rel in _OEM_READERS)
            ):
                offenders.append(f"{rel}:{node.lineno}")
            # `kwargs = {"text": True, ...}` splatted into a call later.
            if isinstance(node, ast.Dict):
                keys = {k.value: v for k, v in zip(node.keys, node.values)
                        if isinstance(k, ast.Constant)}
                text = keys.get("text")
                if (isinstance(text, ast.Constant) and text.value is True
                        and "encoding" not in keys):
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "text-mode subprocess reads must use console_text.subprocess_text_kwargs() "
        f"or explicit UTF-8/replace: {offenders}"
    )


def test_a_python_child_under_minus_I_answers_in_utf8() -> None:
    """The resume check's probes run ``python -I``, which ignores
    ``PYTHONUTF8``; their stdout is a path. The C locale stands in for a
    Windows ANSI code page: without the flag the child cannot write ``é``."""
    env = child_env() if sys.platform == "win32" else child_env(
        {"PATH": "", "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"})
    code = "import sys; print(sys.stdout.encoding, 'caf\\xe9')"
    proc = subprocess.run([sys.executable, "-I", *console_text.UTF8_PYTHON_FLAGS, "-c", code],
                          capture_output=True, env=env, timeout=60,
                          **console_text.subprocess_text_kwargs())
    assert proc.stdout.strip() == "utf-8 caf\u00e9", proc.stderr
