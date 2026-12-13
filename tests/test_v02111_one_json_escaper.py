# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 -- one JSON-escaping helper per shell.

``_lib/json-escape.sh`` (``vco_json_escape``) and ``_lib/json-escape.ps1``
(``ConvertTo-VcoJsonLine``) arrived with 5bca9e54 for pre-tool-use. The older
hooks still carried a private escaper that handled only ``\\`` and ``"``
(every one of them), dropped a carriage return (verify-container-ports),
wrote a tab or another control character raw (post-bash-file-sync,
post-git-commit-kg-sync, pre-bash-context-inject.ps1) or stripped every
control character but the newline, which it wrote raw and so split the row
(kg-sync-debounce). Each of those writers now sources the shared helper and
its private escaper is gone. One of them needed care: kg-sync-debounce is
re-sourced by its detached runner under ``sh``, where the bash-only helper
is unusable, so there it is asked in a bash child.

Every writer is driven END TO END with a value that carries a newline, a
tab, a quote and a backslash, and the output is parsed with ``json.loads``,
which rejects a raw control character inside a string -- so each of these
tests is red on the private escapers.

Left alone on purpose, each with its reason recorded in
``LEFT_WITH_A_PRIVATE_ESCAPER`` below.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.common.pwsh import PWSH_BASE_FLAGS

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / "templates" / "hooks"
LIB = HOOKS / "_lib"
TEMPLATES = REPO / "templates"

#: newline, tab, quote, backslash -- in one value.
NASTY = 'l1\nl2\tq"b\\s'

#: verify-container-ports's private escaper kept those four and lost a
#: carriage return (dropped) and any other control character (written raw):
#: its value carries one of each on top of the four.
NASTY_PORT_CHECK = NASTY + "\rex\x1bescape"

POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the git / interpreter stubs are POSIX shell scripts")


def _need(exe: str) -> str:
    found = shutil.which(exe)
    if not found:
        pytest.skip(f"{exe} not installed")
    return found


def _executable(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


# post-bash-file-sync.sh: the kg-summary re-dispatch payload


def test_post_bash_file_sync_payload_round_trips_a_nasty_path(tmp_path):
    """The payload the hook hands kg-summary-generator.sh is parsed there by
    ``json.loads``; a tab in a node path used to reach it raw, so the
    generator died on its own input and the node was never summarised.

    A newline in the path is NOT fed here: the hook's target list is
    newline-delimited (``read -r``), so such a path is split before any
    escaper is reached -- a separate, older limit this change neither
    introduced nor touched."""
    _need("bash")
    from tests.test_v0295_bash_write_sync import _await, _project, _run_hook

    project = _project(tmp_path)
    summary_stdin = tmp_path / "summary-stdin.txt"
    _executable(project / ".claude" / "hooks" / "kg-summary-generator.sh",
                f'cat > "{summary_stdin}"\nexit 0\n')
    # A single-quoted redirect target keeps all three characters literal.
    name = 'nb"q\\b\tx.md'
    node = project / "knowledge" / name
    node.write_text("# node\n", encoding="utf-8")

    result = _run_hook(project, f"cat > 'knowledge/{name}' <<'NODE'\n# node\nNODE")
    assert result.returncode == 0, result.stderr

    raw = _await(summary_stdin)
    assert raw, "the summary hook was not re-dispatched"
    assert json.loads(raw)["tool_input"]["file_path"] == str(node), raw


# _lib/kg-sync-debounce.sh: the kg_sync_failures.jsonl row


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_kg_sync_failure_row_keeps_control_characters(tmp_path, shell):
    """The private escaper here stripped a tab and every other control
    character of a channel, a project root or an agent type, and (sed being
    line-based) wrote a newline raw, so the row reached the file as two
    broken lines.

    BOTH shells: the lib is re-sourced by the detached IMMEDIATE runner as
    `sh -c` (dash on Debian/Ubuntu), where the shared escaper -- pure bash --
    is a "Bad substitution" that answers an empty string. A row written
    there with empty fields is asserted against here field by field."""
    _need(shell)
    project = tmp_path / "proj"
    project.mkdir()
    metrics = tmp_path / "vct"
    # The stderr excerpt is one line of the sync's log: the tab is its control character.
    sync_log = tmp_path / "sync.log"
    sync_log.write_text("chatter\nkg-sync: ERROR\tno Python environment\n", encoding="utf-8")
    env = child_env(VCT_STATE_DIR=str(metrics), VCT_SESSION_ID="sessJ",
                    VCT_AGENT_ID="laneJ", VCT_AGENT_TYPE=NASTY)
    # Under `sh -c` the lib's own `$0` fallback resolves to `<cwd>/sh`, so
    # its path is preset first -- the shape `_kg_debounce_immediate_snip`
    # hands the detached runner.
    lib = shlex.quote(str(LIB / "kg-sync-debounce.sh"))
    script = (f'_KG_DEBOUNCE_LIB={lib}; . {lib}; '
              f'_kg_debounce_record_failure "{project}" kg 3 "{sync_log}"')
    r = subprocess.run([shell, "-c", script], capture_output=True, text=True,
                       env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    rows_path = metrics / "metrics" / "kg_sync_failures.jsonl"
    lines = [ln for ln in rows_path.read_text().splitlines() if ln.strip()]
    assert len(lines) == 1, lines
    row = json.loads(lines[0])
    assert row["kind"] == "kg_sync_failed"
    assert row["ts"], row
    assert row["project_root"] == str(project), row
    assert row["channel"] == "kg", row
    assert row["exit"] == 3
    assert row["session"] == "sessJ__laneJ", row
    assert row["agent_id"] == "laneJ", row
    assert row["agent_type"] == NASTY, row
    assert row["log"] == str(sync_log), row
    assert row["last_stderr"] == "kg-sync: ERROR\tno Python environment", row


# post-git-commit-kg-sync.{sh,ps1}: the kg-commit-reviews.jsonl row


def _nasty_subject_repo(tmp_path: Path) -> tuple[Path, dict]:
    from tests.test_v02102_w6n_kg_reviewer_fixes import _scratch_repo

    repo, env = _scratch_repo(tmp_path, commits=1)
    real_git = shutil.which("git")
    assert real_git
    subject_file = tmp_path / "subject.txt"
    subject_file.write_text(NASTY, encoding="utf-8")
    # `git log` cannot print a multi-line subject, so the hook's ONE source
    # for the message is stubbed; every other git call is the real one.
    bindir = Path(env["PATH"].split(os.pathsep)[0])
    _executable(bindir / "git",
                f'if [ "$1" = "log" ]; then cat "{subject_file}"; exit 0; fi\n'
                f'exec "{real_git}" "$@"\n')
    return repo, env


POSIX_ONLY
@pytest.mark.parametrize("sibling", ["sh", "ps1"])
def test_post_git_commit_review_row_round_trips_a_nasty_subject(tmp_path, sibling):
    """A commit subject with a tab reached the row raw; the row is one line
    of a JSONL file every reader parses line by line."""
    _need("bash")
    repo, env = _nasty_subject_repo(tmp_path)
    if sibling == "sh":
        argv = ["bash", str(HOOKS / "post-git-commit-kg-sync.sh")]
    else:
        argv = [_need("pwsh"), *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
                str(HOOKS / "post-git-commit-kg-sync.ps1")]
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git commit -m x"},
                          "tool_response": "[main abc123] committed"})
    proc = subprocess.run(argv, cwd=repo, env=env, input=payload,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    ledger = repo / ".claude" / "logs" / "kg-commit-reviews.jsonl"
    lines = [ln for ln in ledger.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
    # One commit, one row: a raw newline in the message split it in two.
    assert len(lines) == 1, lines
    row = json.loads(lines[0])
    assert row["message"] == NASTY, row
    # Same keys, same order as before the shared builder.
    assert list(row) == ["timestamp", "commit", "message", "pid", "broken_install"], row
    assert row["pid"] is None and "kg_reviewer_backend.py is missing" in row["broken_install"]


# verify-container-ports.sh: the container_port_check.jsonl row


def test_verify_container_ports_row_round_trips_a_nasty_reason(tmp_path):
    """The private ``json_str`` dropped a carriage return and wrote any other
    control character (an escape byte from a runtime's own message) raw."""
    _need("bash")
    project = tmp_path / "proj"
    project.mkdir()
    reason_file = tmp_path / "reason.txt"
    reason_file.write_text(NASTY_PORT_CHECK, encoding="utf-8")
    # The runtime resolve is the ONE source of a refusal reason: the stub
    # interpreter answers it with a refused pin whose reason carries the
    # value, and lets every other program the hook spawns do nothing.
    fake_python = _executable(tmp_path / "fake-python", (
        'if [ "$1" = "-m" ] && [ "$2" = "vco_lib.containers" ]; then\n'
        '  printf \'VCO_RUNTIME_STATE=refused\\nVCO_RUNTIME_REQUESTED=1\\nVCO_RUNTIME_REASON=%s\\n\''
        ' "$(printf \'%q\' "$(cat "$FAKEPY_REASON")")"\n'
        '  exit 0\n'
        'fi\n'
        'exit 0\n'))
    env = child_env(CLAUDE_PROJECT_DIR=str(project), VCT_VENV=str(fake_python),
                    FAKEPY_REASON=str(reason_file), STDERR_CAP_DISABLE="1")
    r = subprocess.run(["bash", str(HOOKS / "verify-container-ports.sh")],
                       capture_output=True, text=True, env=env, timeout=120, cwd=str(REPO))
    assert r.returncode == 0, r.stderr
    ledger = project / ".claude" / "logs" / "container_port_check.jsonl"
    lines = [ln for ln in ledger.read_text().splitlines() if ln.strip()]
    assert len(lines) == 1, lines
    row = json.loads(lines[0])
    assert row["hook"] == "verify-container-ports"
    assert row["action"] == "skipped"
    assert row["reason"] == NASTY_PORT_CHECK, row


# pre-bash-context-inject.ps1: the targets / symbols string arrays


@POSIX_ONLY
def test_pre_bash_context_inject_ps1_arrays_round_trip(tmp_path):
    """The private builder escaped only ``\\`` and ``"``: a target path with
    a tab (legal in a Windows file name) reached the pairing state and the
    VCT_PREBASH_TARGETS channel raw, and the channel's reader
    (``json.loads`` in the pre_bash event) dropped the whole list."""
    pwsh = _need("pwsh")
    _need("bash")
    project = tmp_path / "proj"
    project.mkdir()
    want = [NASTY, "plain.md"]
    # What the REAL router hands over: a correctly serialised intent file.
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({"intent": "EDIT", "targets": want,
                                       "symbols": ["sym\tone"]}), encoding="utf-8")
    captured = tmp_path / "captured-targets.json"
    # The stub interpreter stands in for the venv's python: the router call
    # (--intent-out) gets that intent file, the detached pre_bash event
    # record hands back the VCT_PREBASH_TARGETS it was given, and anything
    # else it is asked to run does nothing.
    fake_python = _executable(tmp_path / "fake-python", (
        'out=""; prev=""\n'
        'for a in "$@"; do\n'
        '  if [ "$prev" = "--intent-out" ]; then out="$a"; fi\n'
        '  prev="$a"\n'
        'done\n'
        'if [ -n "$out" ]; then\n'
        '  cat "$FAKEPY_INTENT" > "$out"\n'
        '  echo "context line"\n'
        '  exit 0\n'
        'fi\n'
        'if [ -n "${VCT_PREBASH_TARGETS:-}" ]; then printf \'%s\' "$VCT_PREBASH_TARGETS" > "$FAKEPY_CAPTURE"; fi\n'  # noqa: E501
        'exit 0\n'))
    env = child_env(CLAUDE_PROJECT_DIR=str(project), VCT_VENV=str(fake_python),
                    VCT_INSTALL_ROOT=str(REPO), STDERR_CAP_DISABLE="1",
                    FAKEPY_INTENT=str(intent_file), FAKEPY_CAPTURE=str(captured))
    payload = json.dumps({"tool_name": "Bash", "session_id": "sessP", "tool_use_id": "call1",
                          "tool_input": {"command": "sed -i s/a/b/ vco_lib/x.py"}})
    r = subprocess.run([pwsh, *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
                        str(HOOKS / "pre-bash-context-inject.ps1")],
                       input=payload, capture_output=True, text=True, env=env,
                       timeout=120, cwd=str(REPO))
    assert r.returncode == 0, r.stderr

    states = list((project / ".claude" / "state").glob("bash_task_sessP_*.json"))
    assert len(states) == 1, (states, r.stderr)
    state = json.loads(states[0].read_text(encoding="utf-8"))
    assert state["targets"] == want, state
    assert state["symbols"] == ["sym\tone"], state

    # The event record is spawned detached; its channel value is what the
    # pre_bash payload's reader parses.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not captured.exists():
        time.sleep(0.2)
    assert captured.exists(), "the pre_bash event record was not spawned"
    assert json.loads(captured.read_text(encoding="utf-8")) == want


def test_the_powershell_array_helper_round_trips():
    """``ConvertTo-VcoJsonStringArray`` on its own: one, several, an empty
    element and the empty array (``ConvertTo-Json -InputObject @()`` answers
    ``[[]]`` without the helper's guard)."""
    pwsh = _need("pwsh")
    lib = str(LIB / "json-escape.ps1").replace("'", "''")
    value = NASTY.replace("'", "''")
    script = (
        f". '{lib}'\n"
        f"[Console]::Out.Write((ConvertTo-VcoJsonStringArray @('{value}', 'plain.md', '')))\n"
        "[Console]::Out.Write(\"`n\")\n"
        f"[Console]::Out.Write((ConvertTo-VcoJsonStringArray @('{value}')))\n"
        "[Console]::Out.Write(\"`n\")\n"
        "[Console]::Out.Write((ConvertTo-VcoJsonStringArray @()))\n")
    r = subprocess.run([pwsh, *PWSH_BASE_FLAGS, "-NonInteractive", "-Command", script],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert len(lines) == 3, r.stdout
    assert json.loads(lines[0]) == [NASTY, "plain.md", ""], lines[0]
    assert json.loads(lines[1]) == [NASTY], lines[1]
    assert lines[2] == "[]", lines[2]


# what is left, and why

#: A private escaper that still ships, with the reason it is not migrated.
#: Each entry is a decision for the coordinator, not an oversight.
LEFT_WITH_A_PRIVATE_ESCAPER = {
    # The resolver pair is self-contained BY DESIGN and is relocated as a
    # single file (tests write its text to a temp file and source it), so no
    # path reaches hooks/_lib reliably: vct_project_config.ps1:198-200 says
    # "this script is self-contained ... and does not dot-source hooks/_lib".
    "scripts/vct_project_config.sh": "_rw_json_escape",
    "scripts/vct_project_config.ps1": "ConvertTo-RWJsonString",
    # An ASCII sanitiser for the no-interpreter ledger, not an escaper: its
    # contract (control byte -> space, non-ASCII -> '?', MUST MATCH between
    # the siblings) is pinned by tests/test_v02100_stop_failure_ledger.py
    # ("row['error_message'].isascii()").
    "hooks/stop-failure-notify.sh": "sed 's/\\\\/\\\\\\\\/g; s/\"/\\\\\"/g'",
    "hooks/stop-failure-notify.ps1": "-replace '[\\x00-\\x1f]', ' '",
}

#: The code shapes of a hand-rolled JSON escaper. The three chains are
#: built from the EXACT literal tokens the deleted escapers used (each one
#: doubles `\` and then escapes `"`), so the pattern cannot drift from what
#: it is looking for.
def _chain(*tokens: str) -> re.Pattern[str]:
    return re.compile(r"\s*".join(re.escape(t) for t in tokens))


_ESCAPER_SHAPES = (
    re.compile(r"_pbfs_json_esc\("),
    re.compile(r"_kg_debounce_json_escape\("),
    re.compile(r"\bjson_str\(\)"),
    re.compile(r"^[ \t]*function ConvertTo-VcoJsonStringArray\b", re.M),
    # sed: the two expressions separated by `;` or by `' -e '`.
    re.compile(re.escape(r"s/\\/\\\\/g") + r"[^|\n]*" + re.escape(r's/"/\\"/g')),
    # PowerShell -replace chain.
    _chain("-replace", r"'\\',", r"'\\\\'", "-replace", r"""'"',""", r"'\"'"),
    # .NET Replace chain.
    _chain(r".Replace('\\',", r"'\\')", r""".Replace('"',""", r"'\"')"),
)


@pytest.mark.parametrize("relative", sorted(LEFT_WITH_A_PRIVATE_ESCAPER))
def test_a_left_site_still_matches_its_recorded_reason(relative):
    """The table above describes the tree: if one of these disappears, the
    entry must go with it."""
    text = (TEMPLATES / relative).read_text(encoding="utf-8")
    assert LEFT_WITH_A_PRIVATE_ESCAPER[relative] in text, relative


def test_no_hand_rolled_json_escaper_is_left_outside_the_recorded_sites():
    left = {str(Path("templates") / rel) for rel in LEFT_WITH_A_PRIVATE_ESCAPER}
    offenders = []
    for path in sorted(TEMPLATES.rglob("*")):
        if path.suffix not in (".sh", ".ps1") or str(path.relative_to(REPO)) in left:
            continue
        if path.name in ("json-escape.sh", "json-escape.ps1"):
            continue  # the one home
        code = "\n".join(ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
                         if not ln.lstrip().startswith("#"))
        if any(shape.search(code) for shape in _ESCAPER_SHAPES):
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == [], (
        "hand-rolled JSON escaping outside _lib/json-escape.*: " + ", ".join(offenders))
test_no_hand_rolled_json_escaper_is_left_outside_the_recorded_sites.__doc__ = (
    "Only _lib/json-escape.{sh,ps1} escapes JSON by hand; every other place"
    " that did is either migrated (the tests above drive it) or named in"
    " LEFT_WITH_A_PRIVATE_ESCAPER with its reason.")
