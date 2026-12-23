# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — the external-API-contract CLI oracles.

Pins the wire behavior that ``docs/EXTERNAL_API_CONTRACT.md`` declares stable
for external importers, for the two shipped CLIs:

* ``python -m vco_lib.wait_guard [mode]`` — run through its REAL module entry
  point. Allowed input prints nothing and exits 0; a denied call prints the
  documented ``hookSpecificOutput`` deny envelope on stdout, one ``[wait-guard]``
  line on stderr, and STILL exits 0 (the guard never denies via exit code).
* ``.claude/scripts/bash_security.py`` (source
  ``templates/scripts/bash_security.py``; this repo ships the source) — a
  harmless command exits 0 with empty channels; a positively blocked command
  exits 2 with ``BLOCKED:`` on stderr and nothing on stdout. The two
  informational options are exercised too: ``--credential-file-globs`` (rc0,
  one glob per line on stdout) and ``--data-heredoc`` (rc0 + opener on stdout
  for a pure data here-doc, rc1 otherwise).

The documented contract is the CONTRACT: exit codes and output channels. Rule
REASON prose is deliberately NOT pinned — that text may change without a
contract bump.

Every child runs with :func:`tests.common.child_env.child_env` (no inherited
credentials; the checkout pinned on ``PYTHONPATH``) plus the unroutable
Weaviate sentinel, so nothing here can reach a real backend.

Nothing here executes the scanned command: ``bash_security.py`` reads its input
as TEXT, and the blocked string is only ever handed to that scanner.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.common.child_env import child_env

REPO_ROOT = Path(__file__).resolve().parents[1]
BASH_SECURITY = REPO_ROOT / "templates" / "scripts" / "bash_security.py"

#: Unroutable Weaviate sentinel — no child here may meet a real backend.
WEAVIATE_SENTINEL = "http://127.0.0.1:9"

#: A command the scanner positively blocks. Assembled from parts so no literal
#: destructive one-liner sits in this file; it is passed ONLY as scanner text.
BLOCKED_COMMAND = "rm -rf " + "/"


def _env_overrides(tmp_path: Path) -> dict[str, str]:
    """What every child's :func:`child_env` sets on top of its scrub."""
    return {
        "WEAVIATE_URL": WEAVIATE_SENTINEL,
        "HOME": str(tmp_path / "home"),
        "VCT_STATE_DIR": str(tmp_path / "state"),
        # Explicitly ON so an inherited 'off' cannot make the deny a no-op.
        "VCO_WAIT_GUARD": "on",
    }


def _run_wait_guard(tmp_path: Path, payload: str, mode: str = "pretooluse"):
    return subprocess.run(
        [sys.executable, "-m", "vco_lib.wait_guard", mode],
        input=payload,
        capture_output=True,
        text=True,
        env=child_env(**_env_overrides(tmp_path)),
        timeout=120,
    )


def _run_bash_security(tmp_path: Path, *argv: str, stdin_text: str | None = None):
    return subprocess.run(
        [sys.executable, str(BASH_SECURITY), *argv],
        input=stdin_text if stdin_text is not None else "",
        capture_output=True,
        text=True,
        env=child_env(**_env_overrides(tmp_path)),
        timeout=120,
    )


# ═══════════════════════════════════════════════════════════════════════
# wait_guard — python -m vco_lib.wait_guard
# ═══════════════════════════════════════════════════════════════════════


def test_wait_guard_allowed_input_is_silent_and_exits_zero(tmp_path):
    payload = json.dumps(
        {"session_id": "s-mao", "tool_name": "Bash", "tool_input": {"command": "ls -la"}}
    )
    proc = _run_wait_guard(tmp_path, payload)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "", "an allowed call must print nothing on stdout"
    assert proc.stderr == "", "an allowed call must print nothing on stderr"


def test_wait_guard_deny_uses_the_envelope_and_still_exits_zero(tmp_path):
    payload = json.dumps(
        {
            "session_id": "s-mao",
            "tool_name": "Bash",
            "tool_input": {"command": "sleep 90 && tail /tmp/x.log"},
        }
    )
    proc = _run_wait_guard(tmp_path, payload)
    # The contract: a deny is expressed in the envelope, NEVER in the exit code.
    assert proc.returncode == 0, proc.stderr

    envelope = json.loads(proc.stdout)
    hso = envelope["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "deny"
    assert isinstance(hso["permissionDecisionReason"], str)
    assert hso["permissionDecisionReason"].strip() != ""

    # One visible stderr line, as the doc's "stderr" bullet states.
    assert proc.stderr.startswith("[wait-guard]"), proc.stderr
    assert proc.stderr.strip() != ""


def test_wait_guard_unreadable_input_allows_loudly_and_exits_zero(tmp_path):
    """Bad JSON is an internal error the guard ALLOWS (loudly), never a block."""
    proc = _run_wait_guard(tmp_path, "{not json")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "", "an unreadable payload must not emit a deny envelope"
    assert proc.stderr.startswith("[wait-guard]"), proc.stderr


class _FailingStdin:
    """A stdin double whose read() fails the way a broken pipe/fd would."""

    def read(self, *_args):
        raise OSError("synthetic read failure")


def test_wait_guard_stdin_read_oserror_allows_loudly_and_exits_zero(
    tmp_path, monkeypatch, capsys
):
    """An OSError from stdin.read() is unreadable input too: allow, loudly, rc0."""
    from vco_lib import wait_guard

    for key, value in child_env(**_env_overrides(tmp_path)).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "stdin", _FailingStdin())

    rc = wait_guard.main(["pretooluse"])
    out, err = capsys.readouterr()
    assert rc == 0, err
    assert out == "", "an unreadable payload must not emit a deny envelope"
    assert err.startswith("[wait-guard] internal error (allowing):"), err
    assert "synthetic read failure" in err


# ═══════════════════════════════════════════════════════════════════════
# bash_security.py — the shipped / materialized scanner
# ═══════════════════════════════════════════════════════════════════════


def test_bash_security_harmless_command_exits_zero_and_silent(tmp_path):
    proc = _run_bash_security(tmp_path, "ls -la")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr == ""


def test_bash_security_blocked_command_exits_two_on_stderr(tmp_path):
    # The command is scanned as TEXT; it is never executed here.
    proc = _run_bash_security(tmp_path, BLOCKED_COMMAND)
    assert proc.returncode == 2, proc.stderr
    assert proc.stdout == "", "a block reports on stderr, not stdout"
    assert proc.stderr.startswith("BLOCKED:"), proc.stderr
    # The documented second stderr line names the command.
    assert "Command:" in proc.stderr


def test_bash_security_empty_command_is_safe(tmp_path):
    proc = _run_bash_security(tmp_path, "")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr == ""


# ── the two informational options ──────────────────────────────────────────


def test_credential_file_globs_prints_one_glob_per_line_and_exits_zero(tmp_path):
    proc = _run_bash_security(tmp_path, "--credential-file-globs")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip() != ""]
    assert lines, "the option must print at least one glob"
    # One glob per line: every emitted line is a non-empty pattern, not prose.
    assert all("*" in ln for ln in lines), proc.stdout


def test_data_heredoc_returns_the_opener_and_exits_zero(tmp_path):
    opener = "cat > notes.txt <<'EOF'"
    heredoc = opener + "\nhello world\nEOF"
    proc = _run_bash_security(tmp_path, "--data-heredoc", stdin_text=heredoc)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    # The opener is printed with NO trailing newline.
    assert proc.stdout == opener


def test_data_heredoc_rejects_a_non_heredoc_and_exits_one(tmp_path):
    proc = _run_bash_security(tmp_path, "--data-heredoc", stdin_text="ls -la")
    assert proc.returncode == 1, proc.stderr
    assert proc.stdout == "", "a non-heredoc prints nothing"