# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 r4 guard follow-up -- the hand-off is a POSITIVE decision.

The previous fix (dc58d209) resolved ``$HOME`` in simple assignments and
``for`` lists and withheld the hand-off when a target held an unresolved
variable. A live probe of ``check_command`` then found holes where a confirm
refusal still handed the user a command that deletes the home directory or a
system directory (backticks, ``$(printf ~)``, list-valued variables, ``cd ~ &&
rm -rf .``, bare ``.`` / ``..`` / ``./``).

This pins the replacement design:

* **Rule H** -- ``user_handoff`` is added only when EVERY target of the confirm
  refusal is a resolved literal path (absolute, ``~/…`` or a relative name from
  the cwd), carrying no ``$`` / backtick / ``${`` / glob metacharacter, no ``~``
  but the leading home prefix, and not ``.`` / ``..`` / a ``../…`` climb; and no
  ``cd`` / ``pushd`` sits before the delete. Anything else keeps the refusal and
  prints NO command.
* **Rule N** -- never-delete gets BROADER: a list-valued variable is split and
  each word classified; a command substitution whose text names home / a system
  path is never-delete; a whole-dot target after a ``cd`` to a protected root is
  never-delete.

Both shells are exercised through the real ``check_command``. The PowerShell
tool gains the same structural delete tier (``rm_guard.scan_powershell``), so a
deeper recursive delete is confirm-once and an indeterminable target
(``$var`` / ``$env:``, ``$(…)``, ``.`` / ``..``) is never handed over.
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


# ── the Bash probe table: every command, its class and its hand-off ─────
# (cmd, expected class, expected hand-off). The holes the probe found are
# marked; the keep-working cases keep their class AND their hand-off.

BASH_TABLE = [
    # never-delete: home / system / root, however spelled
    ("D=$HOME; rm -rf $D/", "never", False),
    ('D="$HOME"; rm -rf "$D"', "never", False),
    ('rm -rf "${HOME}/"', "never", False),
    ("rm -rf ~", "never", False),
    ("rm -rf ~/", "never", False),
    ('rm -rf "$HOME"', "never", False),
    ("rm -rf ~/..", "never", False),
    ("rm -rf /home/*", "never", False),
    ("rm -rf /home/prober", "never", False),
    ("rm -rf //home", "never", False),
    ("rm -rf /home/../home", "never", False),
    ("rm -rf /etc/../etc", "never", False),
    ("rm -rf /*", "never", False),
    ("rm -rf /", "never", False),
    ("rm -rf /etc", "never", False),
    ("rm -rf /etc/*", "never", False),
    ("for d in ~ ~/x; do rm -rf $d; done", "never", False),
    ("for d in /etc/*; do rm -rf $d; done", "never", False),
    ("for d in /tmp/a /etc; do rm -rf $d; done", "never", False),
    ("X=/ho; rm -rf ${X}me", "never", False),
    ('X="~"; rm -rf "$X"', "never", False),
    ("X=$HOME; Y=$X; rm -rf $Y", "never", False),
    ("rm -rf $(echo ~)", "never", False),
    ("rm -rf ${HOME}", "never", False),
    ("rm -rf ~prober", "never", False),
    ("rm -rf ~root", "never", False),
    ("rm -rf ~+", "never", False),
    ("rm -rf ~-", "never", False),
    ("rm -rf ~1", "never", False),
    ("cd ~; rm -rf ./", "never", False),
    ("cd /; rm -rf home", "never", False),
    ("cd /etc; rm -rf ../etc", "never", False),
    ("cd $HOME; rm -rf ./*", "never", False),
    ("FOO=bar rm -rf ~", "never", False),
    ("sudo rm -rf ~", "never", False),
    ("time rm -rf ~", "never", False),
    ("nice rm -rf /etc", "never", False),
    ('rm -fr -- "$HOME"', "never", False),
    ("rm -rf -- ~", "never", False),
    ("rm --recursive --force ~", "never", False),
    ("rm -r -f /etc", "never", False),
    ("/bin/rm -rf ~", "never", False),
    ("command rm -rf ~", "never", False),
    ("\\rm -rf ~", "never", False),
    ("exec rm -rf ~", "never", False),
    ("rm -rf ~ &", "never", False),
    ("rm -rf ~; echo ok", "never", False),
    ("(rm -rf ~)", "never", False),
    ("{ rm -rf ~; }", "never", False),
    ("if true; then rm -rf ~; fi", "never", False),
    ("while true; do rm -rf /etc; break; done", "never", False),
    ("case $1 in x) rm -rf ~;; esac", "never", False),
    ('f() { rm -rf "$HOME"; }; f', "never", False),
    ("echo rm -rf ~ | sh", "never", False),
    ('bash -c "rm -rf ~"', "never", False),
    ("sh -c 'rm -rf $HOME'", "never", False),
    ('eval "rm -rf ~"', "never", False),
    ("xargs rm -rf <<< ~", "never", False),
    ("rm -rf $(ls ~)", "never", False),
    ("rm -rf /home/./prober", "never", False),
    ('L="$HOME"; for x in $L; do rm -rf "$x"; done', "never", False),
    ("H=$HOME; rm -rf $H", "never", False),
    ('H="${HOME}"; rm -rf "$H"', "never", False),
    ('H=~; rm -rf "$H"', "never", False),
    ('H=/home/prober; rm -rf "$H"', "never", False),
    ('rm -rf "$HOME" /tmp/x', "never", False),
    ('rm -rf /tmp/x "$HOME"', "never", False),
    ("rm -rf /tmp/x /etc/y", "never", False),
    # the HOLES the probe found: now never-delete (no command) ...
    ("rm -rf `echo $HOME`", "never", False),                 # backticks
    ('rm -rf "$(printf ~)"', "never", False),                # subst holds ~
    ('rm -rf "$(realpath ~)"', "never", False),              # subst holds ~
    ('rm -rf "$(readlink -f /home/prober)"', "never", False),  # subst home
    ('L="$HOME /tmp"; rm -rf $L', "never", False),           # list-valued var
    ('L="/etc /tmp"; rm -rf ${L}', "never", False),          # list-valued var
    ("cd ~ && rm -rf .", "never", False),                    # dot after cd home
    # ... or confirm-once with NO hand-off (Rule H)
    ("rm -rf ~/$X", "confirm", False),
    ('rm -rf "$UNSET_VAR/x"', "confirm", False),
    ("rm -rf $HOME/${X}", "confirm", False),
    ("rm -rf ${HOME:0:4}", "confirm", False),                # substring of HOME
    ("rm -rf ./~", "confirm", False),                        # non-leading ~
    ("rm -rf ../~", "confirm", False),                       # climb + ~
    ('rm -rf "$PWD/.."', "confirm", False),
    ("rm -rf ..", "confirm", False),                         # whole-dot
    ("rm -rf .", "confirm", False),                          # whole-dot
    ("rm -rf ./", "confirm", False),                         # whole-dot
    # keep-working: confirm-once WITH the hand-off (resolved literal targets)
    ("X=~/x; rm -rf $X", "confirm", True),
    ("rm -rf /tmp/x ~/y", "confirm", True),
    ('D=/tmp/somewhere; rm -rf "$D"', "confirm", True),
    ("for d in /tmp/a /tmp/b; do rm -rf $d; done", "confirm", True),
    ("rm -rf /home/prober/proj/x/target", "confirm", True),
    ("rm -rf build", "confirm", True),
    ("rm -rf ./node_modules", "confirm", True),
    # allowed
    ("rm -rf /tmp/x", "allowed", False),
    # reader gaps closed by the v0.2.111 r4 reader-gaps lane (owner 2026-12-14;
    # tests/test_v02111_r4_guard_reader_gaps.py): a called function's rm is
    # judged with the call's argument bound, and a pipe-fed xargs rm from its
    # producer. These were "allowed" here while the gaps were out of scope.
    ('f() { rm -rf "$1"; }; f ~', "never", False),
    ('f() { rm -rf "$1"; }; f "$HOME"', "never", False),
    ('printf "~\\n" | xargs rm -rf', "never", False),
    ("ls ~ | xargs rm -rf", "confirm", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", BASH_TABLE)
def test_bash_guard_table(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd)
    assert _classify(ok, reason) == cls, (cmd, reason)
    assert _has_handoff(reason) == handoff, (cmd, reason)
    if cls == "never":
        assert NEVER in reason and HANDOFF not in reason, reason
    if cls == "confirm" and handoff:
        assert HANDOFF in reason and NEVER not in reason, reason
    if cls == "confirm" and not handoff:
        assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


# ── extra cases that try to defeat Rule H and Rule N ───────────────────

DEFEAT_TABLE = [
    # nested quotes around a resolved deeper path: still confirm + hand-off
    ('rm -rf "${HOME}/proj"', "confirm", True),
    ('rm -rf "$HOME/proj"', "confirm", True),
    # $HOME concatenated with a suffix that is not a path separator
    ("rm -rf ${HOME}x", "confirm", False),
    # parameter-default expansion the guard cannot resolve: no hand-off
    ("rm -rf ${X:-$HOME}", "confirm", False),
    # an assignment inside a subshell does not reach the outer $D: unresolved,
    # confirm-once with no hand-off (the safe outcome)
    ("(D=$HOME); rm -rf $D", "confirm", False),
    # a variable assigned from another variable holding a list
    ('L="$HOME /tmp"; M=$L; rm -rf $M', "never", False),
    ('A=/etc; B=$A; rm -rf $B/x', "never", False),
    # cd -- ~ and pushd place the cwd at home: a whole-dot delete is never
    ("cd -- ~ && rm -rf .", "never", False),
    ("pushd ~ && rm -rf .", "never", False),
    # a cd to a FREE directory places the target outside home: allowed (the
    # cd_seen hand-off suppression only matters when a confirm finding exists)
    ("cd /tmp && rm -rf build", "allowed", False),
    ("pushd /tmp && rm -rf build", "allowed", False),
    # a cd to a deeper HOME directory: confirm-once, but the cd suppresses the
    # hand-off (Rule H)
    ("cd /home/prober/proj && rm -rf build", "confirm", False),
    # a cd AFTER the delete does not suppress the hand-off
    ("rm -rf build && cd /tmp", "confirm", True),
    # a trailing slash on a resolved deeper path keeps the hand-off
    ("rm -rf /home/prober/proj/", "confirm", True),
    ("rm -rf build/", "confirm", True),
    # $HOME itself through two variables
    ("A=$HOME; B=$A; rm -rf $B", "never", False),
    # a glob inside a deeper home directory: confirm, but no hand-off (Rule H)
    ("rm -rf /home/prober/proj/*", "confirm", False),
    ("rm -rf ~/proj/*", "confirm", False),
    # a deeper home path reached through a tracked variable keeps the hand-off
    ("D=/home/prober/proj; rm -rf $D/build", "confirm", True),
    # a list of only safe paths: confirm with the hand-off
    ('L="/tmp/a /tmp/b"; rm -rf $L', "confirm", True),
]


@pytest.mark.parametrize("cmd,cls,handoff", DEFEAT_TABLE)
def test_bash_defeat_table(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd)
    assert _classify(ok, reason) == cls, (cmd, reason)
    assert _has_handoff(reason) == handoff, (cmd, reason)


# ── the PowerShell tool: Rules H and N on its own path logic ───────────

PS_TABLE = [
    # never-delete: roots / home / system (ps_remove_root or structural)
    ("Remove-Item -Recurse -Force C:\\", "never", False),
    ("Remove-Item -Recurse -Force C:\\Windows", "never", False),
    ("Remove-Item -Recurse -Force C:\\Users", "never", False),
    ("Remove-Item -Recurse -Force C:\\Users\\me", "never", False),
    ("Remove-Item -Recurse -Force $HOME", "never", False),
    ('Remove-Item -Recurse -Force "$HOME"', "never", False),
    ("Remove-Item -Recurse -Force $env:USERPROFILE", "never", False),
    ("Remove-Item -Recurse -Force /home/prober", "never", False),
    ("Remove-Item -Recurse -Force /etc", "never", False),
    ("Remove-Item -Recurse -Force ~", "never", False),
    # Rule N: a subexpression whose text names home is never-delete
    ("Remove-Item -Recurse -Force $(Write-Output $HOME)", "never", False),
    ("Set-Location $HOME; Remove-Item -Recurse -Force .", "never", False),
    # confirm-once WITH the hand-off: a resolved deeper literal path
    ("Remove-Item -Recurse -Force C:\\Users\\me\\proj\\build", "confirm", True),
    ("Remove-Item -Recurse -Force $HOME\\proj\\build", "confirm", True),
    ("Remove-Item -Recurse -Force /home/prober/proj/build", "confirm", True),
    # a plain relative literal stays allowed, as the PowerShell tool always
    # treated it (the confirm tier covers home-deep and indeterminable targets)
    ("Remove-Item -Recurse -Force build", "allowed", False),
    # Rule H: an indeterminable target is confirm-once with NO hand-off
    ("Remove-Item -Recurse -Force $undefined\\x", "confirm", False),
    ("Remove-Item -Recurse -Force $env:UNKNOWN\\x", "confirm", False),
    ("Remove-Item -Recurse -Force $(Get-Location)", "confirm", False),
    ("Remove-Item -Recurse -Force .", "confirm", False),
    ("Remove-Item -Recurse -Force ..", "confirm", False),
    # a cd before the delete suppresses the hand-off
    ("Set-Location C:\\Users\\me\\proj; Remove-Item -Recurse build",
     "confirm", False),
    # allowed: a free path, or a plain (non-recursive) file remove
    ("Remove-Item -Recurse -Force C:\\temp\\x", "allowed", False),
    ("Remove-Item C:\\Users\\me\\proj\\notes.txt", "allowed", False),
]


@pytest.mark.parametrize("cmd,cls,handoff", PS_TABLE)
def test_powershell_guard_table(cmd, cls, handoff, guard_env):
    ok, reason = bs.check_command(cmd, shell="powershell")
    assert _classify(ok, reason) == cls, (cmd, reason)
    assert _has_handoff(reason) == handoff, (cmd, reason)
    if cls == "never":
        assert NEVER in reason and HANDOFF not in reason, reason
    if cls == "confirm" and not handoff:
        assert rm_guard.UNRESOLVED_DELETE_NOTE in reason, reason


def test_powershell_home_resolves_to_home(guard_env):
    """$HOME resolves to the home directory: deleting it is never-delete,
    and a deeper path under it is confirm-once (not silently allowed)."""
    ok, reason = bs.check_command("Remove-Item -Recurse -Force $HOME",
                                  shell="powershell")
    assert not ok and _classify(ok, reason) == "never", reason
    ok, reason = bs.check_command("Remove-Item -Recurse -Force $HOME\\proj",
                                  shell="powershell")
    assert not ok and _classify(ok, reason) == "confirm", reason
    assert HOME + "/proj" in reason, reason


def test_powershell_confirm_once_retry_is_allowed(guard_env):
    cmd = "Remove-Item -Recurse -Force C:\\Users\\me\\proj\\build"
    ok, reason = bs.check_command(cmd, shell="powershell")
    assert not ok and _classify(ok, reason) == "confirm", reason
    assert bs.check_command(cmd, shell="powershell") == (True, "")


# ── the suppression lives in ONE shared place (both hooks relay it) ────


def test_handoff_gate_is_the_shared_unresolved_note(guard_env, tmp_path):
    """Rule H is enforced by rm_guard marking the finding unresolved, which
    decide() turns into UNRESOLVED_DELETE_NOTE, which _with_delete_handoff
    honours -- one home, so neither hook needs its own copy."""
    from vco_lib.rm_guard import CONFIRM, Finding, decide
    env = {rm_guard.ENV_SESSION: "s1", rm_guard.ENV_AGENT: "",
           rm_guard.ENV_STATE_DIR: str(tmp_path / "state")}
    # An unresolved confirm finding: decide() appends the note, no command.
    msg = decide("rm -rf .", [Finding(CONFIRM, ".", True)], env=env)
    assert msg is not None and rm_guard.UNRESOLVED_DELETE_NOTE in msg, msg
    assert "exactly this command" not in msg, msg
    # A resolved confirm finding: decide() leaves the note out.
    msg = decide("rm -rf build", [Finding(CONFIRM, "build", False)], env=env)
    assert msg is not None and rm_guard.UNRESOLVED_DELETE_NOTE not in msg, msg
    # The scanner's single gate: the note suppresses the hand-off ...
    reason = "[rm_confirm] Are you sure? " + rm_guard.UNRESOLVED_DELETE_NOTE
    assert bs._with_delete_handoff("rm -rf .", "bash", reason) == reason
    # ... and a resolved confirm refusal DOES get the hand-off.
    resolved = "[rm_confirm] Are you sure you want to delete all the contents?"
    out = bs._with_delete_handoff("rm -rf build", "bash", resolved)
    assert "exactly this command" in out
