# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: what a Python child reads and writes on Windows is not the locale's.

A Python child on Windows talks to a pipe in the ANSI code page. The launcher
writes and reads UTF-8, so a request naming ``C:/Users/José`` arrived as another
path and a reply with an accent was not JSON at all. ``PYTHONIOENCODING=cp1252``
gives the same child on every OS.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from vco_lib import kg_prune_result, kg_vocabulary
from vco_lib.windows_bash import find_bash

REPO_ROOT = Path(__file__).resolve().parents[1]
BASH = find_bash()


def _ansi_child(*args: str, stdin: bytes = b"") -> bytes:
    done = subprocess.run(
        [sys.executable, "-m", *args], input=stdin, capture_output=True, timeout=120, cwd=REPO_ROOT,
        env=child_env(PYTHONIOENCODING="cp1252", PYTHONUTF8="0", PYTHONPATH=str(REPO_ROOT)))
    assert done.stdout, done.stderr.decode("utf-8", "replace")
    return done.stdout


def test_a_reply_with_an_accent_is_json(tmp_path: Path) -> None:
    claude = tmp_path / ".claude"
    claude.mkdir()
    hook = {"type": "command", "command": "echo perché → ✅"}
    (claude / "settings.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}}, ensure_ascii=False), encoding="utf-8")
    out = _ansi_child("vco_lib.hooks_settings", "list", "--with-items", "--project-folder", str(tmp_path))
    assert json.loads(out.decode("utf-8"))["hooks"][0]["command"] == hook["command"]


def test_a_request_with_an_accent_is_read_as_sent(tmp_path: Path) -> None:
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{}\n", encoding="utf-8")
    request = {"set": {"KG_BASE_DIR": "C:/Users/José/caffè"}, "owned_keys": ["KG_BASE_DIR"]}
    out = _ansi_child("vco_lib.config_projection", "write-env-block", "--project-folder", str(tmp_path),
                      stdin=json.dumps(request, ensure_ascii=False).encode("utf-8"))
    assert json.loads(out.decode("utf-8"))["ok"] is True, out
    written = "".join(p.read_text(encoding="utf-8") for p in settings.parent.glob("settings*.json"))
    assert "C:/Users/José/caffè" in written


def test_a_prune_result_names_the_note_in_ascii() -> None:
    """The sync script's output is ASCII on a Windows pipe: a raw é became ``?``."""
    line = kg_prune_result.format_line("knowledge/perché.md", kg_prune_result.STATUSES[0])
    assert line.isascii()
    assert "knowledge/perché.md" in kg_prune_result.parse_lines(line)


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_a_declared_type_keeps_the_vocabularys_line_ends(tmp_path: Path, eol: str) -> None:
    vocab = tmp_path / "knowledge" / "VOCABULARY.md"
    vocab.parent.mkdir()
    text = (REPO_ROOT / "templates" / "knowledge" / "VOCABULARY.md").read_text(encoding="utf-8")
    vocab.write_bytes(text.replace("\n", eol).encode("utf-8"))
    assert kg_vocabulary.extend_vocabulary(tmp_path, ["brandnewtype"]).added
    raw = vocab.read_bytes()
    assert b"brandnewtype" in raw
    crlf = raw.count(b"\r\n")
    assert crlf == (raw.count(b"\n") if eol == "\r\n" else 0)


@pytest.mark.skipif(not BASH, reason="no bash")
def test_the_url_guard_understands_a_python_that_ends_lines_with_crlf(tmp_path: Path) -> None:
    fake = tmp_path / "python"
    fake.write_text("#!/usr/bin/env bash\ncat >/dev/null\nprintf 'block\\r\\n127.0.0.1:8081\\r\\n'\n",
                    encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    lib = REPO_ROOT / "templates" / "hooks" / "_lib" / "ssrf-allowlist.sh"
    done = subprocess.run(
        [str(BASH), "-c", f". {shlex.quote(lib.as_posix())}\nvco_ssrf_python() {{ printf '%s' {shlex.quote(fake.as_posix())}; }}\n"
         "vco_ssrf_run http://x/ /nowhere\nprintf '%s|%s|' \"$_vco_ssrf_verdict\" \"$_vco_ssrf_pairs\""],
        capture_output=True, timeout=60, env=dict(os.environ))
    assert done.stdout == b"block|127.0.0.1:8081|", done.stderr


# ─── a reader whose input never ends ────────────────────────────────────


def _reader(limit: float) -> "subprocess.Popen[bytes]":
    code = ("import sys\nfrom vco_lib import console_text as c\n"
            f"sys.stdout.write(ascii(c.read_stdin_utf8({limit})))")
    return subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, cwd=REPO_ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env())


def test_a_reader_whose_input_never_ends_leaves_by_itself():
    """Children of killed hooks waited on Windows for a day and a half."""
    child = _reader(0.5)
    assert child.stdin is not None and child.stderr is not None and child.stdout is not None
    try:
        child.stdin.write(b"{")
        child.stdin.flush()
        assert child.wait(timeout=60) == 1  # stdin is still open here
        assert b"never finished its input" in child.stderr.read()
    finally:
        child.kill()
        for stream in (child.stdin, child.stdout, child.stderr):
            stream.close()


def test_a_complete_input_is_read_whole():
    out, err = _reader(30).communicate("a\r\nJosé".encode("utf-8"), timeout=60)
    assert (out.decode("ascii"), err) == (ascii("a\nJosé"), b"")


def test_the_limit_is_longer_than_every_hook_timeout():
    root = REPO_ROOT / "templates"
    timeouts = [int(n) for f in root.rglob("settings*.template")
                for n in re.findall(r'"timeout":\s*(\d+)', f.read_text(encoding="utf-8"))]
    assert timeouts
    from vco_lib.console_text import STDIN_LIMIT_S

    assert STDIN_LIMIT_S > max(timeouts)


@pytest.mark.parametrize("args", [
    ["vco_lib.gateway_preflight"],
    ["vco_lib.kill_guard", "rewrite"],
    ["vco_lib.kill_guard", "static"],
    ["vco_lib.wait_guard", "pretooluse"],
    ["vco_lib.bash_write_targets"],
    ["vco_lib.git_commit_gate"],
    ["vco_lib.inject_intent", "classify"],
    ["vco_lib.recent_files", "--project", "."],
    ["vco_lib.powershell_command", "translate"],
])
def test_every_hook_helper_reads_through_the_bounded_reader(args):
    """Run for real with the limit lowered and an input that never ends."""
    code = ("import runpy, sys\nfrom vco_lib import console_text as c\nreal = c.read_stdin_utf8\n"
            "c.read_stdin_utf8 = lambda *_a: real(0.5)\n"
            f"sys.argv = {args!r}\nrunpy.run_module({args[0]!r}, run_name='__main__')")
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                             cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             env=child_env())
    assert child.stdin is not None and child.stderr is not None
    try:
        child.wait(timeout=60)
        assert b"never finished its input" in child.stderr.read()
    finally:
        child.kill()
        child.stdin.close()
        child.stderr.close()


# ─── files and help texts ───────────────────────────────────────────────


@pytest.mark.parametrize("module", [
    "codegraph_ignore_file", "codegraph_resync", "config_projection", "embedding_enrichment",
    "local_models_ops", "openai_key", "project_init"])
def test_help_does_not_die_on_an_arrow(module):
    """An arrow is not in the Windows code page: ``--help`` ended in a traceback."""
    # The entry point's own hardening, told that this is Windows.
    code = ("import runpy, sys\nfrom vco_lib import console_text as c\nreal = c.harden_stdio\n"
            "c.harden_stdio = lambda *a, **k: real(*a, **{**k, 'platform': 'win32'})\n"
            f"sys.argv = ['x', '--help']\nrunpy.run_module('vco_lib.{module}', run_name='__main__')")
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT,
                          capture_output=True, timeout=120,
                          env=child_env(PYTHONIOENCODING="cp1252", PYTHONUTF8="0"))
    assert b"UnicodeEncodeError" not in done.stderr, done.stderr.decode("utf-8", "replace")


_MERGE_BLOCK = """
import sys, pathlib
import install
target = pathlib.Path(sys.argv[1])
sys.platform = sys.argv[2] if len(sys.argv) > 2 else sys.platform
install.update_merge_notification_block(target, ["CLAUDE.md"])
"""


def _ansi_python(code: str, *args: str) -> None:
    """Run ``code`` where a file opened without an encoding is cp1252."""
    prelude = ("import builtins, io, pathlib\n"
               "def _open(self, mode='r', buffering=-1, encoding=None, errors=None, newline=None):\n"
               "    if 'b' not in mode and encoding in (None, 'locale'): encoding = 'cp1252'\n"
               "    return io.open(self, mode, buffering, encoding, errors, newline)\n"
               "pathlib.Path.open = _open\n"
               "pathlib.Path.read_text = lambda s, encoding=None, errors=None: "
               "s.open('r', encoding=encoding, errors=errors).read()\n"
               "def _w(s, data, encoding=None, errors=None, newline=None):\n"
               "    with s.open('w', encoding=encoding, errors=errors, newline=newline) as f: f.write(data)\n"
               "pathlib.Path.write_text = _w\n")
    done = subprocess.run([sys.executable, "-c", prelude + code, *args], cwd=REPO_ROOT,
                          capture_output=True, timeout=120, env=child_env(PYTHONPATH=str(REPO_ROOT)))
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")


def test_the_merge_note_leaves_the_users_file_readable(tmp_path):
    """An update that found a conflict wrote its note into CONTEXT_STATE.md in
    the Windows code page; the file was then no text any reader could open."""
    target = tmp_path / "CONTEXT_STATE.md"
    target.write_text("# perché ✅\n", encoding="utf-8")
    _ansi_python(_MERGE_BLOCK, str(target))
    assert "# perché ✅" in target.read_text(encoding="utf-8")


def test_a_file_left_unreadable_by_an_earlier_update_is_repaired(tmp_path):
    target = tmp_path / "CONTEXT_STATE.md"
    before = "# perché\n## Pending merge — read this\n".encode("cp1252")
    target.write_bytes(before)
    _ansi_python(_MERGE_BLOCK, str(target), "win32")
    assert "# perché\n## Pending merge — read this" in target.read_text(encoding="utf-8")
    assert (tmp_path / "CONTEXT_STATE.md.bak").read_bytes() == before


def test_a_file_in_another_encoding_is_left_alone_elsewhere(tmp_path):
    """Only Windows wrote its code page: on Linux and macOS it is the user's."""
    target = tmp_path / "CONTEXT_STATE.md"
    target.write_bytes("# привет\n".encode("koi8-r"))
    _ansi_python(_MERGE_BLOCK, str(target), "linux")
    assert target.read_bytes() == "# привет\n".encode("koi8-r")


@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])
def test_a_character_the_code_page_lacks_never_ends_a_vco_lib_command(errors):
    """``python -m vco_lib.<module>`` on Windows with its output in a pipe: an
    arrow in a --help text ended the command. Imported any other way, vco_lib
    leaves the streams alone. ``surrogateescape`` is what Python itself gives a
    piped stdout on Windows."""
    code = ("import sys\nsys.platform = 'win32'\nsys.argv = [{argv!r}]\nimport vco_lib\n"
            "print('caf\\u00e9 \\u2192 done')\n")
    env = child_env(PYTHONIOENCODING=f"cp1252:{errors}")
    run = subprocess.run([sys.executable, "-c", code.format(argv="-m")], env=env,
                         capture_output=True, timeout=60, check=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout.decode("cp1252").strip() == "caf\u00e9 -> done"
    other = subprocess.run([sys.executable, "-c", code.format(argv="host.py")], env=env,
                           capture_output=True, timeout=60, check=False)
    assert b"UnicodeEncodeError" in other.stderr


def test_a_folder_reads_as_no_file_where_windows_says_permission_denied(tmp_path, monkeypatch):
    """The commit reviewer's snapshot meets a repository inside the project
    that git does not ignore: one untracked entry that is a folder."""
    from vco_lib import kg_reviewer_guard as guard

    def denied(_self):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", denied)
    assert guard._read_bytes(tmp_path) is None
    locked = tmp_path / "locked.md"
    locked.write_text("mine", encoding="utf-8")
    with pytest.raises(PermissionError):
        guard._read_bytes(locked)


@pytest.mark.parametrize("declared, wanted", [("", b"a - b\n"), ("utf-8", "a \u2014 b\n".encode())])
def test_a_message_of_a_vco_module_is_readable_by_its_reader(declared, wanted):
    """A dash went out as the single byte 0x97: garbage in the launcher, which
    reads UTF-8, and in PowerShell, which reads the OEM code page."""
    code = ("import sys\nsys.platform = 'win32'\nsys.argv = ['-m']\n"
            "sys.stderr.reconfigure(encoding='cp1252')\n"
            "import vco_lib\nprint('a \u2014 b', file=sys.stderr)\n")
    env = child_env()
    env.pop("PYTHONUTF8", None)
    env["PYTHONIOENCODING"] = declared
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60, env=env)
    assert done.stderr.replace(b"\r", b"") == wanted
