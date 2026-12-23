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
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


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
                             cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert child.stdin is not None and child.stderr is not None
    try:
        child.wait(timeout=60)
        assert b"never finished its input" in child.stderr.read()
    finally:
        child.kill()
        child.stdin.close()
        child.stderr.close()
