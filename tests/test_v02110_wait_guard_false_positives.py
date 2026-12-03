# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 (lane HOOKS) — two wait-guard false positives, measured on a
user machine:

* ``bash -n script.sh`` (a syntax check: the shell PARSES the file and runs
  nothing) was refused when the script contained a polling loop;
* ``timeout 600 bash -c 'until grep -q X f; do sleep 20; done'`` was refused
  although the literal whole-command timeout bounds it.

The guard now refuses only commands that actually RUN an unbounded wait.
Both directions are pinned: the act (still refused) and the leave-alone
(now allowed). Red-proof: reverting either fix in ``vco_lib/wait_guard.py``
turns the leave-alone cases red (noted in the lane report).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from vco_lib import wait_guard as wg

POLL = "#!/bin/bash\nuntil grep -q ready /tmp/x.log; do sleep 5; done\n"


def _eval(tmp_path: Path, command: str, cwd: Path, *,
          background: bool = False) -> str | None:
    tool_input: dict = {"command": command}
    if background:
        tool_input["run_in_background"] = True
    payload = {"session_id": "s-v02110", "tool_name": "Bash",
               "tool_input": tool_input, "cwd": str(cwd)}
    return wg.evaluate(payload, env={}, state_root=tmp_path / "state",
                       now=1000.0)


@pytest.fixture
def scripts(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    (d / "poll.sh").write_text(POLL, encoding="utf-8")
    return d


class TestSyntaxCheckRunsNothing:
    @pytest.mark.parametrize("command", [
        "bash -n poll.sh",
        "sh -n poll.sh",
        "bash -nv poll.sh",
        "bash -xn poll.sh",
        "zsh -n poll.sh",
        "bash -o noexec poll.sh",
        "for f in poll.sh; do bash -n \"$f\"; done",
        "bash -n poll.sh && echo syntax ok",
    ])
    def test_noexec_is_allowed(self, tmp_path, scripts, command):
        assert _eval(tmp_path, command, scripts) is None, command

    @pytest.mark.parametrize("command", [
        "bash poll.sh",
        "bash -x poll.sh",
        "bash -e -u poll.sh",
        "bash -o pipefail poll.sh",
        # options AFTER the script name are the script's own arguments
        "bash poll.sh -n",
        "sh poll.sh",
    ])
    def test_running_the_script_is_still_refused(self, tmp_path, scripts,
                                                 command):
        reason = _eval(tmp_path, command, scripts)
        assert reason is not None, command
        assert "in script" in reason

    def test_shell_operand_reads_noexec(self):
        assert wg._shell_operand(["bash", "-n", "f.sh"]) == ("noexec", None)
        assert wg._shell_operand(["bash", "-o", "noexec", "f.sh"]) == (
            "noexec", None)
        assert wg._shell_operand(["bash", "-o", "pipefail", "f.sh"]) == (
            "file", "f.sh")
        assert wg._shell_operand(["bash", "f.sh", "-n"]) == ("file", "f.sh")
        # H-5: last setting wins (+n / +o noexec re-enables execution)
        assert wg._shell_operand(["bash", "-n", "+n", "f.sh"]) == ("file", "f.sh")
        assert wg._shell_operand(["bash", "-o", "noexec", "+o", "noexec", "f.sh"]) == (
            "file", "f.sh")
        assert wg._shell_operand(["bash", "-n", "+o", "noexec", "f.sh"]) == (
            "file", "f.sh")
        assert wg._shell_operand(["bash", "-o", "noexec", "+n", "f.sh"]) == (
            "file", "f.sh")
        assert wg._shell_operand(["bash", "+n", "-n", "f.sh"]) == ("noexec", None)
        assert wg._shell_operand(["bash", "+o", "noexec", "-o", "noexec", "f.sh"]) == (
            "noexec", None)
        assert wg._shell_operand(["bash", "-n", "--", "+n", "f.sh"]) == (
            "noexec", None)

    @pytest.mark.parametrize("command", [
        # H-5: +n / +o noexec after -n / -o noexec re-enables execution
        "bash -n +n poll.sh",
        "bash -o noexec +o noexec poll.sh",
        "bash -n +o noexec poll.sh",
        "bash -o noexec +n poll.sh",
        "bash -nv +nv poll.sh",
    ])
    def test_noexec_disabled_later_still_refused(self, tmp_path, scripts,
                                                 command):
        reason = _eval(tmp_path, command, scripts)
        assert reason is not None, command
        assert "in script" in reason

    @pytest.mark.parametrize("command", [
        "bash +n -n poll.sh",
        "bash +o noexec -o noexec poll.sh",
        "bash -n -- +n",
    ])
    def test_noexec_reenabled_last_is_allowed(self, tmp_path, scripts,
                                             command):
        assert _eval(tmp_path, command, scripts) is None, command


class TestLiteralTimeoutBoundsTheWait:
    @pytest.mark.parametrize("command", [
        "timeout 600 bash -c 'until grep -q X f; do sleep 20; done'",
        "timeout 30 bash -c 'while true; do sleep 1; done'",
        "timeout -k 5 600 bash -c 'until test -f done.flag; do sleep 10; done'",
        "timeout 60 watch ls",
        "timeout 30 tail -f app.log",
        "timeout 3600 bash poll.sh",
        "bash -c 'timeout 120 bash -c \"until curl -s u; do sleep 2; done\"'",
    ])
    def test_bounded_wait_is_allowed(self, tmp_path, scripts, command):
        assert _eval(tmp_path, command, scripts) is None, command

    @pytest.mark.parametrize("command", [
        # no wrapper at all
        "until grep -q X f; do sleep 20; done",
        # a bounded sibling never blesses an unbounded one (review E-1)
        "timeout 5 ls; until grep -q X f; do sleep 15; done",
        # a non-literal bound is no bound
        "timeout $N bash -c 'while true; do sleep 1; done'",
        # a plain sleep in no loop is a fixed pause: the fixed-sleep rule
        # judges it exactly as without the wrapper
        "timeout 5 sleep 3",
        "timeout 30 bash -c 'sleep 30'",
    ])
    def test_unbounded_or_plain_sleep_still_refused(self, tmp_path, scripts,
                                                    command):
        assert _eval(tmp_path, command, scripts) is not None, command

    def test_silenced_condition_is_refused_even_when_bounded(self, tmp_path,
                                                             scripts):
        command = ("timeout 600 bash -c "
                   "'until grep -q X f 2>/dev/null; do sleep 20; done'")
        reason = _eval(tmp_path, command, scripts)
        assert reason is not None
        assert "stderr away" in reason
        assert "background" not in reason, (
            "a foreground refusal must not call the command a background one")
        assert "run_in_background" not in reason

    @pytest.mark.parametrize("command", [
        # H-1: GNU timeout 0 disables the timeout (runs forever)
        "timeout 0 bash -c 'while true; do sleep 1; done'",
        "timeout 0s watch ls",
        "timeout 0.0 tail -f app.log",
        "timeout 0m bash poll.sh",
        "timeout 0h bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout 0d bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout -k 5 0 bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout --foreground 0 bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout -s KILL 0 bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout -- 0 bash -c 'until grep -q X f; do sleep 5; done'",
        # GNU timeout does not accept ms suffix
        "timeout 500ms bash -c 'while true; do sleep 1; done'",
        # Over MAX_LITERAL_TIMEOUT_S (3600 s = 1 h)
        "timeout 999999 bash -c 'while true; do sleep 1; done'",
        "timeout 3601 bash poll.sh",
        "timeout 2h bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout 30d watch ls",
        "timeout -k 5 999999 bash -c 'while true; do sleep 1; done'",
        "timeout --foreground 999999 bash -c 'while true; do sleep 1; done'",
    ])
    def test_zero_invalid_or_over_cap_timeout_is_refused(self, tmp_path,
                                                         scripts, command):
        assert _eval(tmp_path, command, scripts) is not None, command

    @pytest.mark.parametrize("command", [
        "timeout 0 bash -c 'while true; do sleep 1; done'",
        "timeout -s KILL 0 bash -c 'while true; do sleep 1; done'",
        "timeout 999999 bash -c 'while true; do sleep 1; done'",
    ])
    def test_zero_or_over_cap_timeout_also_refused_in_background(self, tmp_path,
                                                                 scripts,
                                                                 command):
        assert _eval(tmp_path, command, scripts, background=True) is not None, command

    @pytest.mark.parametrize("command", [
        "timeout --foreground 600 bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout -k 0 600 bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout -s KILL 30 bash -c 'while true; do sleep 1; done'",
        "timeout -- 600 bash -c 'until grep -q X f; do sleep 5; done'",
        "timeout 1h bash poll.sh",
    ])
    def test_positive_within_cap_timeout_flags_allowed(self, tmp_path, scripts,
                                                       command):
        assert _eval(tmp_path, command, scripts) is None, command

    @pytest.mark.parametrize("background", [False, True])
    def test_second_loop_silencing_stderr_is_refused(self, tmp_path, scripts,
                                                     background):
        # H-6: judge every loop, not only the first
        command = ('timeout 600 bash -c '
                   '"until a; do sleep 1; done; '
                   'until b 2>/dev/null; do sleep 1; done"')
        reason = _eval(tmp_path, command, scripts, background=background)
        assert reason is not None
        assert "stderr away" in reason

    def test_nested_second_wrapper_silencing_stderr_is_refused(self, tmp_path,
                                                               scripts):
        command = ('timeout 600 bash -c '
                   '"timeout 30 bash -c \'until a; do sleep 1; done\'; '
                   'timeout 30 bash -c \'until b 2>/dev/null; do sleep 1; done\'"')
        reason = _eval(tmp_path, command, scripts)
        assert reason is not None
        assert "stderr away" in reason

    def test_two_clean_loops_inside_timeout_are_allowed(self, tmp_path,
                                                        scripts):
        command = ('timeout 600 bash -c '
                   '"until a; do sleep 1; done; until b; do sleep 1; done"')
        assert _eval(tmp_path, command, scripts) is None
