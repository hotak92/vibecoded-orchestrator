# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 r4 guard reader gaps -- function bodies and pipe-fed rm.

Owner ruling 2026-12-14 put two reader gaps IN SCOPE:

* **Gap 1** -- a shell function's ``rm`` was never judged (the body hides
  behind the ``f() {`` header and the call's verb is ``f``, not ``rm``), and
  the call's argument was never bound to ``$1``. Now the body is judged at
  the CALL with the call's arguments bound to ``$1..$n`` / ``$@`` / ``$*``:
  a bound ``~`` / ``$HOME`` / system path is HARD; a parameter with no (or an
  unresolved) argument is confirm-once with NO hand-off; a resolved literal
  deeper target is confirm-once WITH the hand-off (Rule H). A definition
  that is never called runs nothing; nested calls are depth-bounded.
* **Gap 2** -- ``… | xargs rm -rf`` has no operand, so nothing was judged.
  Now a pipe-fed recursive/force rm with no operands (or an ``xargs -I{}``
  placeholder) is judged from its producer: a producer whose literal words
  name home/system (``printf "~\\n"``, ``echo /etc``, ``echo "$HOME"``) is
  HARD; a listing producer's argument names the PARENT of what is deleted
  (``ls ~`` -> home contents -> confirm; ``ls /etc`` -> system contents ->
  HARD); otherwise the list is indeterminable -> confirm-once, NO hand-off.

Both are Bash syntax; the PowerShell tool keeps its own structural tier
(a regression table below pins it unchanged). Everything runs through the
real ``check_command``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from vco_lib import rm_guard

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "templates" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bash_security as bs  # noqa: E402  # pyright: ignore[reportMissingImports]

HOME = "/home/prober"
HANDOFF = "hand it to the user: ask them to run"
NEVER = ("This target is never deleted by an agent, and its deletion is not "
         "handed to the user as a command either.")


@pytest.fixture
def guard_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", HOME)
    monkeypatch.setenv(rm_guard.ENV_SESSION, "s1")
    monkeypatch.setenv(rm_guard.ENV_AGENT, "")
    monkeypatch.setenv(rm_guard.ENV_STATE_DIR, str(tmp_path / "state"))


def _classify(ok: bool, reason: str) -> str:
    if ok:
        return "allowed"
    if reason.startswith(("[rm_root]", "[ps_remove_root]")):
        return "never"
    if reason.startswith("[rm_confirm]"):
        return "confirm"
    return "other:" + reason.split(" ", 1)[0]


def _has_handoff(reason: str) -> bool:
    return "exactly this command" in reason


# ── Gap 1: a called function's rm, with the call's arguments bound ─────
# (cmd, expected class, expected hand-off)

FUNC_TABLE = [
    # the two reproduced holes: a bound ~ / $HOME is never-delete
    ('f() { rm -rf "$1"; }; f ~', "never", False),
    ('f() { rm -rf "$1"; }; f "$HOME"', "never", False),
    ('f() { rm -rf "$1"; }; f "${HOME}"', "never", False),
    ('f() { rm -rf "$1"; }; f /etc', "never", False),
    ('f() { rm -rf "$1"; }; f /home/prober', "never", False),
    # a resolved literal deeper target: confirm-once WITH the hand-off
    ('f() { rm -rf "$1"; }; f /tmp/x', "confirm", True),
    ('f() { rm -rf "$1"; }; f /home/prober/proj/build', "confirm", True),
    # a literal body target judged as written
    ('f() { rm -rf build; }; f', "confirm", True),
    ('f() { rm -rf ~/proj/build; }; f', "confirm", True),
    ('f() { rm -rf ~; }; f', "never", False),
    ('f() { rm -rf "$HOME"; }; f', "never", False),
    ('f() { rm -rf /etc; }; f', "never", False),
    # a parameter with NO argument at the call: indeterminable, no hand-off
    ('f() { rm -rf "$1"; }; f', "confirm", False),
    ('f() { rm -rf "$1"; }; f "$UNSET"', "confirm", False),
    ('f() { rm -rf "$2"; }; f /tmp/x', "confirm", False),
    # a definition that is never called runs nothing
    ('f() { rm -rf "$1"; }; true', "allowed", False),
    ('f() { rm -rf build; }; true', "allowed", False),
    ('f() { rm -rf "$1"; }', "allowed", False),
    # called twice with different args: judged per call (the ~ call is HARD)
    ('f() { rm -rf "$1"; }; f /tmp/a; f ~', "never", False),
    ('f() { rm -rf "$1"; }; f /tmp/a; f /tmp/b', "confirm", True),
    # subshell-bodied function
    ('f() ( rm -rf "$1" ); f ~', "never", False),
    ('f() ( rm -rf "$1" ); f /tmp/x', "confirm", True),
    # the `function` keyword form
    ('function f { rm -rf "$1"; }; f ~', "never", False),
    ('function f() { rm -rf "$1"; }; f ~', "never", False),
    # a function calling another function (nested), argument threaded through
    ('g() { rm -rf "$1"; }; f() { g "$1"; }; f ~', "never", False),
    ('g() { rm -rf "$1"; }; f() { g "$1"; }; f /tmp/x', "confirm", True),
    # a body-local variable assigned from the argument
    ('f() { local x="$1"; rm -rf "$x"; }; f ~', "never", False),
    ('f() { local x="$1"; rm -rf "$x"; }; f /tmp/x', "confirm", True),
    # shift renumbers the positional bindings
    ('f() { shift; rm -rf "$1"; }; f a ~', "never", False),
    ('f() { shift 2; rm -rf "$1"; }; f a b ~', "never", False),
    # "$@" / "$*" with several arguments: every word judged
    ('f() { rm -rf "$@"; }; f ~ /etc', "never", False),
    ('f() { rm -rf "$@"; }; f /tmp/a /tmp/b', "confirm", True),
    ('f() { rm -rf "$*"; }; f ~ /etc', "never", False),
    ('f() { rm -rf "$@"; }; f', "confirm", False),
    # eval of a function call (the call is walked at depth+1)
    ('f() { rm -rf "$1"; }; eval "f ~"', "never", False),
    # a body may use an OUTER assignment
    ('D=/tmp/x; f() { rm -rf "$D"; }; f', "confirm", True),
    ('D=$HOME; f() { rm -rf "$D"; }; f', "never", False),
    # a cd before the call suppresses the hand-off (Rule H)
    ('cd /home/prober/proj; f() { rm -rf build; }; f', "confirm", False),
    # a non-recursive body rm of a plain file is allowed
    ('f() { rm "$1"; }; f /home/prober/proj/notes.txt', "allowed", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", FUNC_TABLE)
def test_function_body_table(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd)
    assert _classify(ok, reason) == cls, (cmd, reason)
    assert _has_handoff(reason) == handoff, (cmd, reason)
    if cls == "never":
        assert NEVER in reason and HANDOFF not in reason, reason
    if cls == "confirm" and handoff:
        assert HANDOFF in reason and NEVER not in reason, reason
    if cls == "confirm" and not handoff:
        assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


# ── Gap 2: a pipe-fed xargs rm with no operands ────────────────────────

PIPE_TABLE = [
    # the producer's literal word IS the deleted target: home/system -> HARD
    ('printf "~\\n" | xargs rm -rf', "never", False),
    ('echo /etc | xargs rm -rf', "never", False),
    ('echo "$HOME" | xargs rm -rf', "never", False),
    ('echo "~" | xargs rm -rf', "never", False),
    ('printf "%s\\n" "$HOME" | xargs rm -rf', "never", False),
    ('printf "/etc\\n" | xargs rm -rf', "never", False),
    # a listing producer: home CONTENTS -> confirm; system CONTENTS -> HARD
    ('ls ~ | xargs rm -rf', "confirm", False),
    ('ls "$HOME" | xargs rm -rf', "confirm", False),
    ('ls /etc | xargs rm -rf', "never", False),
    # an indeterminable / non-protected producer: confirm, NO hand-off
    ('echo /tmp/x | xargs rm -rf', "confirm", False),
    ('echo $(cat list) | xargs rm -rf', "confirm", False),
    ('cat filelist | xargs rm -rf', "confirm", False),
    # xargs option variants still read the targets from the pipe
    ('printf "~\\n" | xargs -0 rm -rf', "never", False),
    ('printf "~\\n" | xargs -n1 rm -rf', "never", False),
    ('printf "~\\n" | xargs -n 1 rm -rf', "never", False),
    # xargs -I{} placeholder: the operand comes from the pipe
    ('printf "/etc\\n" | xargs -I{} rm -rf {}', "never", False),
    ('printf "/tmp/x\\n" | xargs -I{} rm -rf {}', "confirm", False),
    ('ls ~ | xargs -I{} rm -rf {}', "confirm", False),
    # explicit operands are judged AND the producer is judged on top (G3):
    # xargs appends the pipe's lines to the operands, so a system producer is
    # never-delete even alongside a free operand.
    ('xargs rm -rf ~/p/q', "confirm", True),
    ('echo /etc | xargs rm -rf /tmp/x', "never", False),
    # find -delete stays a documented limit (not implemented)
    ('find . -delete', "allowed", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", PIPE_TABLE)
def test_pipe_fed_rm_table(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd)
    assert _classify(ok, reason) == cls, (cmd, reason)
    assert _has_handoff(reason) == handoff, (cmd, reason)
    if cls == "never":
        assert NEVER in reason and HANDOFF not in reason, reason
    if cls == "confirm" and not handoff:
        assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


def test_pipe_confirm_names_the_pipe(guard_env):
    ok, reason = bs.check_command("ls ~ | xargs rm -rf")
    assert not ok and _classify(ok, reason) == "confirm", reason
    assert "pipe" in reason, reason
    assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


# ── depth bound: a call chain past MAX_NESTING_DEPTH is confirm, no hand-off ─

def test_deeply_nested_call_with_rm_is_confirm_no_handoff(guard_env):
    # f5 -> f4 -> f3 -> f2 -> f1 -> f0(rm): past the walk budget the rm is
    # not resolved, so it is confirm-once with NO hand-off (never allowed).
    cmd = (
        'f0() { rm -rf "$1"; }; '
        'f1() { f0 "$1"; }; f2() { f1 "$1"; }; f3() { f2 "$1"; }; '
        'f4() { f3 "$1"; }; f5() { f4 "$1"; }; f5 ~'
    )
    ok, reason = bs.check_command(cmd)
    assert not ok and _classify(ok, reason) == "confirm", reason
    assert not _has_handoff(reason), reason
    assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


# ── confirm-once retry still works for the new shapes ──────────────────

@pytest.mark.parametrize("cmd", [
    'f() { rm -rf build; }; f',
    'f() { rm -rf "$1"; }; f /tmp/x',
    'ls ~ | xargs rm -rf',
])
def test_confirm_once_retry_is_allowed(cmd, guard_env):
    ok, reason = bs.check_command(cmd)
    assert not ok and _classify(ok, reason) == "confirm", reason
    assert bs.check_command(cmd) == (True, ""), cmd


# ── the PowerShell tool is unchanged (the gaps are Bash syntax) ────────

PS_REGRESSION = [
    ("Remove-Item -Recurse -Force C:\\", "never", False),
    ("Remove-Item -Recurse -Force $HOME", "never", False),
    ("Remove-Item -Recurse -Force C:\\Users\\me\\proj\\build", "confirm", True),
    ("Remove-Item -Recurse -Force $undefined\\x", "confirm", False),
    ("Remove-Item -Recurse -Force build", "allowed", False),
    ("Remove-Item C:\\Users\\me\\proj\\notes.txt", "allowed", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", PS_REGRESSION)
def test_powershell_regression(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd, shell="powershell")
    assert _classify(ok, reason) == cls, (cmd, reason)
    assert _has_handoff(reason) == handoff, (cmd, reason)


# ── scan-level pins for the new reader (unit, no store) ────────────────

def test_scan_binds_call_argument():
    f = rm_guard.scan('f() { rm -rf "$1"; }; f ~', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_pipe_producer_home_is_hard():
    f = rm_guard.scan('printf "~\\n" | xargs rm -rf', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_pipe_indeterminable_is_confirm_unresolved():
    f = rm_guard.scan('ls ~ | xargs rm -rf', HOME)
    assert f and all(x.tier == rm_guard.CONFIRM for x in f), f
    assert all(x.unresolved for x in f), f


def test_definition_only_is_not_judged():
    assert rm_guard.scan('f() { rm -rf "$1"; }; true', HOME) == []
