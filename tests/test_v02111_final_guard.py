# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 FINAL guard review (G1-G12) -- the deletion guard's reader gaps.

The independent FINAL review predicted a set of inputs the guard would allow or
hand to the user; the coordinator confirmed each through the real
``check_command``. This pins the fixes. The governing principle (owner ruling,
three rounds of evidence): uncertainty degrades to "refused, NO command", never
to "allowed" and never to "hand it to the user". A hand-off is a POSITIVE
decision -- every target a resolved literal path whose real place the guard can
vouch for. The legitimate leave-alone cases keep working (the seven
hand-off lines and the free ``/tmp/x``).

* G1  a function body containing ``${…}`` is registered (brace TOKENS, not
      characters); an unterminated rm-bearing body fails closed.
* G2  a definition reached through an indirect / trap / condition reference is
      judged in place, not hidden by span suppression.
* G3  an xargs-wrapped rm fed by a pipe / ``-a FILE`` / stdin redirect judges the
      producer ON TOP of its operands.
* G4  a variable/positional target is hand-off-eligible only with exactly one
      clean depth-0 ``;``/newline assignment writer; any other writer taints it.
* G5  brace alternatives are expanded before classifying; ``{`` bars the hand-off.
* G6  a cd/pushd/popd anywhere (condition, callee) suppresses the hand-off and a
      callee's cwd reaches the caller.
* G7  an rm as an if/while/until condition, or inside a trap string, is judged.
* G8  ``~user`` is never hand-off-eligible and never shows an assumed
      ``/home/<user>`` path.
* G9  PowerShell normalises ``..``, confirms a pipeline-fed remove with no path,
      and scans remove verbs inside ``{ }`` blocks.
* G10 a producer argument that classifies HARD makes the command HARD.
* G11 the system-directory set is widened; ``/proc/self/root`` resolves; ``/tmp``
      itself is confirm-once no-hand-off while ``/tmp/x`` stays free.
* G12 ``_cd_target`` uses the real home; redirect tokens are not rm operands.

Everything runs through the real ``check_command`` (both shells).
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


def _assert_row(cmd, cls, handoff, ok, reason):
    assert _classify(ok, reason) == cls, (cmd, reason)
    assert _has_handoff(reason) == handoff, (cmd, reason)
    if cls == "never":
        assert NEVER in reason and HANDOFF not in reason, reason
    if cls == "confirm" and handoff:
        assert HANDOFF in reason and NEVER not in reason, reason
    if cls == "confirm" and not handoff:
        assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


# ── the confirmed FINAL inputs, Bash (cmd, class, hand-off) ────────────

FINAL_BASH = [
    # G1: ${…} bodies are registered and judged at the call
    ('f() { rm -rf "${1}"; }; f ~', "never", False),
    # ${1:?} is a parameter expansion the guard does not fully model: the body
    # is judged but the target stays indeterminable -> confirm, NO hand-off.
    ('cleanup() { rm -rf "${1:?}"; }; cleanup "$HOME"', "confirm", False),
    # G2: a definition reached through trap / indirect / condition is judged
    ('cleanup() { echo bye; rm -rf "$HOME"; }; trap cleanup EXIT', "never", False),
    ('f() { :; rm -rf /tmp/x ~; }; g=f; $g', "never", False),
    ('f() { rm -rf "$1"; }; if f ~; then :; fi', "never", False),
    ('f() { rm -rf "$1"; }; while f ~; do break; done', "never", False),
    # G3: the producer is judged ON TOP of the operands
    ('echo ~ | xargs rm -rf /tmp/x', "never", False),
    ('echo ~ | xargs rm -rf build', "never", False),
    ('xargs -a list rm -rf', "confirm", False),
    # G4: a stale / multi-writer / special-writer variable is never handed over
    ('D=$HOME; false && D=/tmp/x; rm -rf "$D"', "confirm", False),
    ('D=/tmp/x; if true; then D=$HOME; fi; rm -rf "$D"', "confirm", False),
    ('D=/tmp/x; export D=$HOME; rm -rf $D', "confirm", False),
    ('D=/tmp/x; read D <<< "$HOME"; rm -rf "$D"', "confirm", False),
    ('set_d() { D=$HOME; }; D=/tmp/x; set_d; rm -rf "$D"', "confirm", False),
    ('D=$HOME; : $(D=/tmp/x); rm -rf "$D"', "confirm", False),
    ('f() { set -- "$HOME"; rm -rf "$1"; }; f /tmp/x', "confirm", False),
    ('HOME=/; rm -rf ~/etc', "confirm", False),
    # G5: brace expansion — any protected alternative is never-delete
    ('rm -rf /{etc,usr}', "never", False),
    ('rm -rf /{home,tmp/x}', "never", False),
    ('rm -rf {/etc,/tmp/x}', "never", False),
    ('rm -rf ~/{,x}', "never", False),
    # G6: a cd the reader does not see still suppresses the hand-off
    ('if cd /; then rm -rf home; fi', "never", False),
    ('go() { cd /; }; go; rm -rf etc', "never", False),
    ('popd; rm -rf build', "confirm", False),
    # G7: an rm as a condition / in a trap string is judged
    ('if rm -rf /tmp/x ~; then :; fi', "never", False),
    ('while rm -rf /tmp/x "$HOME"; do :; done', "never", False),
    ('trap \'rm -rf /tmp/x "$HOME"\' EXIT', "never", False),
    # G8: ~user is never handed over, never shows an assumed /home/<user>
    # (Windows has no such accounts: the target stays unknown, so it asks)
    ('rm -rf ~root/.ssh', "confirm" if sys.platform == "win32" else "never", False),
    ('rm -rf ~www-data/html', "confirm" if sys.platform == "win32" else "never", False),
    # G10: a producer naming the target itself is never-delete
    ('echo "$HOME" | xargs rm -rf', "never", False),
    ('find ~ -maxdepth 0 | xargs rm -rf', "never", False),
    ('realpath ~ | xargs rm -rf', "never", False),
    # G11: the widened system set + /proc/self/root resolution
    ('rm -rf /bin/', "never", False),
    ('rm -rf /lib/', "never", False),
    ('rm -rf /sbin/', "never", False),
    ('rm -rf /opt', "never", False),
    ('rm -rf /srv', "never", False),
    ('rm -rf /proc/self/root/etc', "never", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", FINAL_BASH)
def test_final_bash_table(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd)
    _assert_row(cmd, cls, handoff, ok, reason)


# ── the confirmed FINAL inputs, PowerShell ─────────────────────────────

FINAL_PS = [
    # G9: .. normalised back to a protected root
    (r'Remove-Item -Recurse -Force C:\Users\me\x\..\..', "never", False),
    (r'Remove-Item -Recurse -Force C:\Users\me\..\..\Windows', "never", False),
    # G9: a pipeline-fed remove verb with no path is indeterminable
    ('Get-Item $HOME | Remove-Item -Recurse -Force', "confirm", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", FINAL_PS)
def test_final_ps_table(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd, shell="powershell")
    _assert_row(cmd, cls, handoff, ok, reason)


# ── the leave-alone cases keep their class AND their hand-off ──────────

KEEP = [
    ("X=~/x; rm -rf $X", "confirm", True),
    ("rm -rf /tmp/x ~/y", "confirm", True),
    ('D=/tmp/somewhere; rm -rf "$D"', "confirm", True),
    ("for d in /tmp/a /tmp/b; do rm -rf $d; done", "confirm", True),
    ("rm -rf /home/prober/proj/x/target", "confirm", True),
    ("rm -rf build", "confirm", True),
    ("rm -rf ./node_modules", "confirm", True),
    ("rm -rf /tmp/x", "allowed", False),
    # a single clean writer stays eligible even with a trailing redirect (G12)
    ("rm -rf build > /tmp/log", "confirm", True),
    ('D=/home/prober/proj; rm -rf $D/build', "confirm", True),
    ('L="/tmp/a /tmp/b"; rm -rf $L', "confirm", True),
    # a free target with a glued stderr redirect is not over-blocked (G12)
    ("rm -rf /tmp/x 2>/dev/null", "allowed", False),
    # brace expansion of only-free alternatives stays free (G5)
    ("rm -rf /tmp/{a,b}", "allowed", False),
    # /proc/self/root resolves to the real path: a free target stays free (G11)
    ("rm -rf /proc/self/root/tmp/x", "allowed", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", KEEP)
def test_leave_alone_cases(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd)
    _assert_row(cmd, cls, handoff, ok, reason)


# ── G11: /tmp itself is confirm-once no-hand-off; under it stays free ──

@pytest.mark.parametrize("cmd,cls", [
    ("rm -rf /tmp", "confirm"),
    ("rm -rf /tmp/", "confirm"),
    ("rm -rf /tmp/x", "allowed"),
    ("rm -rf /proc/self/root", "never"),
])
def test_scratch_root_and_proc_root(cmd, cls, guard_env):
    ok, reason = bs.check_command(cmd)
    assert _classify(ok, reason) == cls, (cmd, reason)
    if cls == "confirm":
        assert not _has_handoff(reason), reason


# ── G1: an unterminated rm-bearing definition fails closed ─────────────

@pytest.mark.parametrize("cmd", [
    'f() { rm -rf "$1"',
    'f() { rm -rf build',
])
def test_unterminated_definition_fails_closed(cmd, guard_env):
    ok, reason = bs.check_command(cmd)
    assert not ok and _classify(ok, reason) == "confirm", (cmd, reason)
    assert not _has_handoff(reason), reason
    assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


# ── G4: a single CONDITIONAL writer is still not hand-off-eligible ─────

@pytest.mark.parametrize("cmd", [
    'false && D=/tmp/x; rm -rf "$D"',
    'D=/tmp/x; D=/tmp/y; rm -rf "$D"',
])
def test_single_conditional_or_second_writer_taints(cmd, guard_env):
    ok, reason = bs.check_command(cmd)
    assert not ok and _classify(ok, reason) == "confirm", (cmd, reason)
    assert not _has_handoff(reason), reason


# ── G9: a remove verb inside a { } block is scanned ────────────────────

@pytest.mark.parametrize("cmd,cls,handoff", [
    (r'if ($x) { Remove-Item -Recurse -Force C:\Users\me }', "never", False),
    (r'& { Remove-Item -Recurse -Force C:\Users\me\proj\build }', "confirm", True),
    ('Get-ChildItem | Remove-Item -Recurse -Force', "confirm", False),
])
def test_ps_block_and_pipeline(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd, shell="powershell")
    _assert_row(cmd, cls, handoff, ok, reason)


# ── G8: the refusal never names an assumed /home/<user> path ───────────

def test_user_tilde_never_shows_assumed_home(guard_env):
    ok, reason = bs.check_command("rm -rf ~root/.ssh")
    assert not ok, reason
    assert "/home/root" not in reason, reason


# ── scan-level pins for the new readers (unit, no store) ───────────────

def test_scan_brace_tokens_register_body():
    f = rm_guard.scan('f() { rm -rf "${1}"; }; f ~', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_indirect_call_judged_in_place():
    f = rm_guard.scan('f() { :; rm -rf /tmp/x ~; }; g=f; $g', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_condition_rm_judged():
    f = rm_guard.scan('if rm -rf /tmp/x ~; then :; fi', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_trap_body_judged():
    f = rm_guard.scan('trap \'rm -rf /tmp/x "$HOME"\' EXIT', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_producer_on_top_of_operands():
    f = rm_guard.scan('echo ~ | xargs rm -rf /tmp/x', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_brace_expansion_protected_alternative():
    f = rm_guard.scan('rm -rf /{etc,usr}', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_callee_cd_reaches_caller():
    f = rm_guard.scan('go() { cd /; }; go; rm -rf etc', HOME)
    assert any(x.tier == rm_guard.HARD for x in f), f


def test_scan_path_producer_hard():
    for cmd in ('find ~ -maxdepth 0 | xargs rm -rf', 'realpath ~ | xargs rm -rf'):
        f = rm_guard.scan(cmd, HOME)
        assert any(x.tier == rm_guard.HARD for x in f), (cmd, f)


def test_classify_widened_system_dirs():
    for t in ("/bin", "/lib", "/lib64", "/sbin", "/opt", "/srv", "/proc",
              "/sys", "/run", "/opt/thing", "/proc/self/root/etc"):
        assert rm_guard.classify_target(t, HOME) == rm_guard.HARD, t
    # /tmp itself is NOT never-delete (it is the scratch root); under it free
    assert rm_guard.classify_target("/tmp", HOME) is None
    assert rm_guard.classify_target("/tmp/x", HOME) is None


def test_brace_expand_helper():
    assert rm_guard._brace_expand("/{etc,usr}") == ["/etc", "/usr"]
    assert rm_guard._brace_expand("~/{,x}") == ["~/", "~/x"]
    assert rm_guard._brace_expand("/tmp/x") == ["/tmp/x"]
    assert rm_guard._brace_expand("${1}") == ["${1}"]  # parameter, not a brace


def test_redirect_not_an_operand():
    ops, stdin = rm_guard._rm_args_and_stdin(["-rf", "/tmp/x", "2>/dev/null"])
    assert ops == ["-rf", "/tmp/x"] and stdin is None
    ops, stdin = rm_guard._rm_args_and_stdin(["-rf", "<<<", "~"])
    assert ops == ["-rf"] and stdin == ("<<<", "~")
