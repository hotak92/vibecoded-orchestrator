# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 (lane HOOKS) — the shell hooks' command prefilter.

``pre-bash-context-inject`` and ``wait-guard`` were registered as 46 and 22
``if``-filtered handlers; Claude Code started one process per MATCHING
handler, so one compound command started dozens. Each is now ONE handler
that checks the command itself, before any Python starts, against the
committed table ``templates/hooks/_lib/command-prefilter.txt``.

Pinned here:

* the table is exactly what ``vco_lib.hook_prefilter.render()`` derives from
  the decision modules' own tables (rule B lock, both directions);
* the classifier verbs all reach the table (no dead classifier branch) and
  every table word reaches a live classifier branch;
* OLD RULE SEMANTICS (table-driven): every command a v0.2.109 ``if`` rule
  matched — emulated the way the harness matched them, per subcommand —
  still passes the prefilter, in the Python reference AND in the ``.sh`` and
  ``.ps1`` readers; routine commands that matched no rule still start no
  Python;
* the three readers agree on a corpus (``.ps1`` needs ``pwsh``; skipped,
  and said so, where it is absent).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS
from vco_lib import hook_prefilter as hp

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / "templates" / "hooks" / "_lib"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "settings_templates_v0.2.109"
PWSH = shutil.which("pwsh")

TOOLS = {"pre-bash-context-inject": ("Bash", "PowerShell"),
         "wait-guard": ("Bash",)}


# ── the old harness `if` matching, emulated ───────────────────────────────

def _old_rules(stem: str) -> list[str]:
    doc = json.loads((FIXTURE / "linux.json").read_text(encoding="utf-8"))
    return [h["if"] for g in doc["hooks"]["PreToolUse"] for h in g["hooks"]
            if f"/{stem}.sh" in h["command"] and "if" in h
            and not h["if"].startswith("Read(")]


def _subcommands(command: str) -> list[str]:
    parts = re.split(r"&&|\|\||;|\||\n", command)
    return [re.sub(r"\s+", " ", p).strip() for p in parts if p.strip()]


def _old_rule_matches(rule: str, tool: str, command: str) -> bool:
    """One permission rule against one command, per subcommand, as the
    harness matched them (prefix glob; ``x *`` also matches a bare ``x``;
    PowerShell rules are case-insensitive and see aliases canonicalized)."""
    from vco_lib.powershell_command import SPELLINGS

    m = re.fullmatch(r"(Bash|PowerShell)\((.*)\)", rule)
    assert m, rule
    if m.group(1) != tool:
        return False
    pat = m.group(2)
    for sub in _subcommands(command):
        if tool == "PowerShell":
            first, _, rest = sub.partition(" ")
            canon = SPELLINGS.get(first.lower())
            if canon:
                sub = (canon + (" " + rest if rest else ""))
            sub_cmp, pat_cmp = sub.lower(), pat.lower()
        else:
            sub_cmp, pat_cmp = sub, pat
        if pat_cmp.endswith(" *"):
            word = pat_cmp[:-2]
            if sub_cmp == word or sub_cmp.startswith(word + " "):
                return True
        elif pat_cmp.endswith("*"):
            if sub_cmp.startswith(pat_cmp[:-1]):
                return True
        elif sub_cmp == pat_cmp:
            return True
    return False


#: Commands each v0.2.109 rule matched (one or more per rule, compound ones
#: included) plus commands no rule matched.
BASH_CORPUS = [
    "cat vco_lib/packs.py", "head -n 5 a.py", "tail -n 40 build.log",
    "sed -n 1,80p a.py", "grep -rn build_parser vco_lib", "rg -n foo",
    "git show HEAD:a.py", "git  show HEAD", "git grep -n foo", "git diff --stat",
    "git log --oneline -3", "less a.py", "more a.py", "diff a b", "bat a.py",
    "nl a.py", "awk '{print}' a", "ag foo", "ack foo", "egrep foo a",
    "fgrep foo a", "git blame a.py", "perl -pi -e s/a/b/ a.py",
    "ruby -pi -e g a.py", "cd vco_lib && cat packs.py", "tee out.txt",
    "cp a b", "mv a b", "echo x > f", "printf 'x\\n' >> f",
    "cd /repo && git fetch | tail -3; echo; git log -1",
    "sleep 5", "watch ls", "while true; do sleep 1; done",
    "until test -f x; do sleep 2; done", "timeout 30 bash -c 'sleep 1'",
    "ls -la", "wc -l a", "bash poll.sh", "sh -c true", "source env.sh",
    ". env.sh", "./poll.sh", "eval 'sleep 1'", "coproc sleep 1",
    "case x in x) sleep 1;; esac", "true", ":",
    "git status && sleep 3 && git log",
    # matched no v0.2.109 rule:
    "git status", "npm test", "cargo check --offline", "python -m pytest -q",
    "git add -A && git commit -m wip", "make build", "docker ps",
    "pip list", "node scripts/x.js", "git fetch --all",
]
PS_CORPUS = [
    "Get-Content a.py", "gc a.py", "cat a.py", "type a.py",
    "Select-String -Pattern foo -Path a.py", "sls foo a.py",
    "Set-Location src", "cd src", "Push-Location src", "Copy-Item a b",
    "Move-Item a b", "Set-Content f x", "Add-Content f x", "Out-File f",
    "Tee-Object f", "Write-Output x", "echo x", "rg foo", "git show HEAD",
    "git grep -n foo", "git diff --stat",
    "git log -1", "git blame a.py",
    "get-content a.py", "GET-CONTENT a.py",
    # matched no v0.2.109 rule:
    "git status", "Get-Process", "npm test", "dotnet build",
]

#: Routine commands that must NOT start the decision module's Python.
ROUTINE = ["git status", "npm test", "cargo check --offline",
           "python -m pytest -q", "git add -A && git commit -m wip",
           "make build", "docker ps", "pip list", "git fetch --all",
           "git rev-parse HEAD"]


def _ref(stem: str, tool: str, command: str) -> bool:
    return hp.may_match(hp.spellings_by_hook()[stem], command,
                        ignore_case=(tool == "PowerShell"))


# ── the table ─────────────────────────────────────────────────────────────

def test_committed_table_is_rendered_from_the_decision_modules():
    committed = hp.table_path().read_text(encoding="utf-8")
    assert committed == hp.render(), (
        "templates/hooks/_lib/command-prefilter.txt is stale: run "
        "`python -m vco_lib.hook_prefilter render > "
        "templates/hooks/_lib/command-prefilter.txt`")
    assert hp.parse(committed) == hp.spellings_by_hook()
    assert hp.main(["check"]) == 0


def test_table_ships_with_the_hook_libs():
    import fnmatch

    from vco_lib.bundle_globs import hook_lib_data_globs
    assert any(fnmatch.fnmatch(hp.TABLE_RELPATH.name, g)
               for g in hook_lib_data_globs())
    assert hp.TABLE_RELPATH.parent == Path("templates") / "hooks" / "_lib"


def test_every_classifier_verb_reaches_the_table_and_back():
    from vco_lib import inject_intent as ii

    words = set(hp.spellings_by_hook()["pre-bash-context-inject"])
    plain = (ii._READ_VERBS | ii._SEARCH_VERBS | ii._EDIT_RULE_VERBS
             | ii._CHAIN_RULE_VERBS)
    gits = {f"git {s}*" for s in ii._GIT_READ_SUBS | ii._GIT_SEARCH_SUBS}
    assert plain <= words, f"dead classifier branches: {sorted(plain - words)}"
    assert gits <= words
    bash_words = {w for w in words if w.islower() and " " not in w}
    from vco_lib.powershell_command import SPELLINGS
    extra = bash_words - plain - set(SPELLINGS)
    assert not extra, f"table words with no classifier verb: {sorted(extra)}"


@pytest.mark.parametrize("verb", sorted(
    __import__("vco_lib.inject_intent", fromlist=["x"])._READ_VERBS
    | __import__("vco_lib.inject_intent", fromlist=["x"])._SEARCH_VERBS))
def test_each_read_search_word_reaches_a_live_branch(verb):
    from vco_lib.inject_intent import classify_bash

    sample = (f"{verb} build_parser" if verb in
              ("grep", "rg", "ag", "ack", "egrep", "fgrep")
              else f"{verb} vco_lib/packs.py")
    assert _ref("pre-bash-context-inject", "Bash", sample)
    assert classify_bash(sample).intent in ("READ", "SEARCH")


# ── the old rule semantics, table-driven ───────────────────────────────────

def _cases():
    for stem in TOOLS:
        for tool in TOOLS[stem]:
            corpus = BASH_CORPUS if tool == "Bash" else PS_CORPUS
            rules = _old_rules(stem)
            for cmd in corpus:
                old = any(_old_rule_matches(r, tool, cmd) for r in rules)
                yield stem, tool, cmd, old


CASES = list(_cases())


def test_corpus_exercises_every_old_rule():
    for stem in TOOLS:
        for rule in _old_rules(stem):
            tool = rule.split("(")[0]
            corpus = BASH_CORPUS if tool == "Bash" else PS_CORPUS
            assert any(_old_rule_matches(rule, tool, c) for c in corpus), (
                f"no corpus command exercises {stem} rule {rule!r}")


@pytest.mark.parametrize("stem,tool,cmd,old", CASES)
def test_reference_keeps_every_old_match(stem, tool, cmd, old):
    if old:
        assert _ref(stem, tool, cmd), (
            f"{stem}: {cmd!r} matched a v0.2.109 if rule but the prefilter "
            f"would skip it")


@pytest.mark.parametrize("cmd", ROUTINE)
@pytest.mark.parametrize("stem", sorted(TOOLS))
def test_routine_commands_start_no_python(stem, cmd):
    assert not _ref(stem, "Bash", cmd), cmd


def test_case_counts_for_bash_only():
    words = hp.spellings_by_hook()["wait-guard"]
    assert not hp.may_match(words, "git show HEAD")          # HEAD != head
    assert hp.may_match(words, "head -3 f")
    pb = hp.spellings_by_hook()["pre-bash-context-inject"]
    assert hp.may_match(pb, "GC a.py", ignore_case=True)
    assert not hp.may_match(pb, "GC a.py")


# ── the shell readers agree with the reference ─────────────────────────────

def _payload(tool: str, command: str) -> str:
    return json.dumps({"session_id": "s", "tool_name": tool,
                       "tool_input": {"command": command,
                                      "description": "show the head of it"}})


def _sh_answers(stem: str, items: list[tuple[str, str]]) -> list[bool]:
    script = (f'. "{LIB}/command-prefilter.sh"\n'
              'while IFS= read -r -d "" tool && IFS= read -r -d "" p; do\n'
              f'  if vco_command_prefilter {stem} "{" ".join(TOOLS[stem])}" "$p"; '
              'then echo 1; else echo 0; fi\n'
              'done\n')
    data = "".join(f"{t}\0{_payload(t, c)}\0" for t, c in items)
    out = subprocess.run(["bash", "-c", script], input=data, text=True,
                         capture_output=True, check=True, timeout=120).stdout
    return [line == "1" for line in out.split()]


def _ps_answers(stem: str, items: list[tuple[str, str]], tmp_path) -> list[bool]:
    data = tmp_path / f"{stem}.json"
    data.write_text(json.dumps([_payload(t, c) for t, c in items]),
                    encoding="utf-8")
    tools = ",".join(f"'{t}'" for t in TOOLS[stem])
    script = tmp_path / "run.ps1"
    script.write_text(
        f'. "{LIB}/command-prefilter.ps1"\n'
        f'$items = Get-Content -Raw "{data}" | ConvertFrom-Json\n'
        'foreach ($p in $items) {\n'
        f"  if (Test-VcoCommandPrefilter -Hook '{stem}' -Tools @({tools}) -Payload $p) "
        "{ '1' } else { '0' }\n"
        '}\n', encoding="utf-8")
    assert PWSH is not None
    out = subprocess.run([PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
                          str(script)], text=True, capture_output=True,
                         check=True, timeout=120).stdout
    return [line == "1" for line in out.split()]


def _reader_items(stem):
    items = [(t, c) for s, t, c, _ in CASES if s == stem]
    items += [("Bash", c) for c in ROUTINE]
    items += [("Bash", "x.cat foo"), ("Bash", "cat\tfile"), ("Bash", "a;cat f"),
              ("Bash", 'bash -c "sleep 2"'), ("Bash", "echo $(cat f)"),
              ("Read", "anything"), ("Bash", "multi\nline && cat f")]
    return items


def _expected(stem, items):
    out = []
    for tool, cmd in items:
        if tool not in TOOLS[stem]:
            out.append(True)  # another tool: the hook decides, never skipped
        else:
            out.append(_ref(stem, tool, cmd))
    return out


@pytest.mark.parametrize("stem", sorted(TOOLS))
def test_sh_reader_matches_the_reference(stem):
    items = _reader_items(stem)
    assert _sh_answers(stem, items) == _expected(stem, items)


@pytest.mark.skipif(PWSH is None, reason="pwsh not installed: .ps1 reader not run")
@pytest.mark.parametrize("stem", sorted(TOOLS))
def test_ps1_reader_matches_the_reference(stem, tmp_path):
    items = _reader_items(stem)
    assert _ps_answers(stem, items, tmp_path) == _expected(stem, items)


def test_sh_reader_never_skips_when_it_cannot_read(tmp_path):
    """No table → run; a payload with no tool name → run (fail toward the
    decision module, never toward silence)."""
    lib = tmp_path / "command-prefilter.sh"
    lib.write_text((LIB / "command-prefilter.sh").read_text(encoding="utf-8"),
                   encoding="utf-8")
    script = (f'. "{lib}"; vco_command_prefilter wait-guard Bash '
              '\'{"tool_name":"Bash","tool_input":{"command":"git status"}}\'; '
              'echo $?')
    assert subprocess.run(["bash", "-c", script], capture_output=True,
                          text=True, check=True).stdout.strip() == "0"


# ── H-4: CRLF table handling, LF gitattributes & fail-open on empty/unreadable ─

def test_committed_table_is_lf_and_gitattributes_pins_it():
    raw = hp.table_path().read_bytes()
    assert b"\r" not in raw, "command-prefilter.txt must ship with LF line endings"
    attrs = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "templates/hooks/_lib/*.txt" in attrs and "eol=lf" in attrs


@pytest.mark.parametrize("flavour", [
    pytest.param("sh", id="sh", marks=pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash .sh leg; Windows runs the .ps1 sibling: this test's [ps1] param")),
    pytest.param("ps1", id="ps1", marks=pytest.mark.skipif(
        PWSH is None, reason="pwsh not installed: .ps1 reader not run")),
])
def test_crlf_prefilter_table_still_matches_and_skips_accurately(flavour,
                                                                 tmp_path):
    """H-4: a CRLF copy of command-prefilter.txt must behave identically to
    the LF table (never silently skipping wait-guard or pre-bash)."""
    crlf_bytes = hp.table_path().read_bytes().replace(b"\r\n", b"\n").replace(
        b"\n", b"\r\n")
    (tmp_path / "command-prefilter.txt").write_bytes(crlf_bytes)
    cases = [
        ("wait-guard", "Bash", "sleep 60", True),
        ("wait-guard", "Bash", "./poll.sh", True),
        ("wait-guard", "Bash", "bash poll.sh", True),
        ("wait-guard", "Bash", "git status", False),
        ("pre-bash-context-inject", "Bash", "cat foo.py", True),
        ("pre-bash-context-inject", "Bash", "git diff --stat", True),
        ("pre-bash-context-inject", "Bash", "git status", False),
    ]
    if flavour == "sh":
        lib = tmp_path / "command-prefilter.sh"
        lib.write_text((LIB / "command-prefilter.sh").read_text(encoding="utf-8"),
                       encoding="utf-8")
        for stem, tool, cmd, expected in cases:
            payload = _payload(tool, cmd)
            tools = " ".join(TOOLS[stem])
            script = (f'. "{lib}"\n'
                      f'if vco_command_prefilter {stem} "{tools}" "$PAYLOAD"; '
                      'then echo 1; else echo 0; fi\n')
            import os as _os
            env = dict(_os.environ, PAYLOAD=payload)
            out = subprocess.run(["bash", "-c", script], env=env,
                                 capture_output=True, text=True, check=True).stdout.strip()
            assert (out == "1") is expected, f"{stem} {cmd!r}: got {out!r}"
    else:
        assert PWSH is not None
        lib = tmp_path / "command-prefilter.ps1"
        lib.write_text((LIB / "command-prefilter.ps1").read_text(encoding="utf-8"),
                       encoding="utf-8")
        for stem, tool, cmd, expected in cases:
            payload = _payload(tool, cmd)
            tools = ",".join(f"'{t}'" for t in TOOLS[stem])
            runner = tmp_path / "run.ps1"
            runner.write_text(
                f'. "{lib}"\n'
                f'$p = $env:PAYLOAD\n'
                f"if (Test-VcoCommandPrefilter -Hook '{stem}' -Tools @({tools}) -Payload $p) "
                "{ '1' } else { '0' }\n",
                encoding="utf-8",
            )
            import os as _os
            env = dict(_os.environ, PAYLOAD=payload)
            out = subprocess.run([PWSH, *PWSH_BASE_FLAGS, "-NonInteractive",
                                  "-File", str(runner)], env=env,
                                 capture_output=True, text=True, check=True).stdout.strip()
            assert (out == "1") is expected, f"{stem} {cmd!r}: got {out!r}"


@pytest.mark.parametrize("flavour", [
    pytest.param("sh", id="sh"),
    pytest.param("ps1", id="ps1", marks=pytest.mark.skipif(
        PWSH is None, reason="pwsh not installed: .ps1 reader not run")),
])
@pytest.mark.parametrize("table_kind", ["empty", "comments_only", "unreadable"])
def test_prefilter_fails_open_on_empty_or_unreadable_table(flavour, table_kind,
                                                           tmp_path):
    """H-4: an empty, comment-only or unreadable table must fail OPEN (run
    the decision module — return 0 / $true), never skip."""
    import os as _os
    import sys as _sys
    tbl = tmp_path / "command-prefilter.txt"
    if table_kind == "empty":
        tbl.write_bytes(b"")
    elif table_kind == "comments_only":
        tbl.write_bytes(b"# comment only\r\n   \r\n")
    elif table_kind == "unreadable":
        if _sys.platform == "win32" or (hasattr(_os, "geteuid") and _os.geteuid() == 0):
            pytest.skip("chmod 000 readability guard requires non-root POSIX")
        tbl.write_bytes(hp.table_path().read_bytes())
        tbl.chmod(0o000)
    try:
        payload = _payload("Bash", "git status")
        if flavour == "sh":
            lib = tmp_path / "command-prefilter.sh"
            lib.write_text((LIB / "command-prefilter.sh").read_text(encoding="utf-8"),
                           encoding="utf-8")
            script = (f'. "{lib}"\n'
                      'vco_command_prefilter wait-guard Bash "$PAYLOAD"\n'
                      'echo $?\n')
            env = dict(_os.environ, PAYLOAD=payload)
            r = subprocess.run(["bash", "-c", script], env=env,
                               capture_output=True, text=True, check=True)
            assert r.stdout.strip() == "0", f"stderr={r.stderr!r}"
            assert "Permission denied" not in r.stderr
        else:
            assert PWSH is not None
            lib = tmp_path / "command-prefilter.ps1"
            lib.write_text((LIB / "command-prefilter.ps1").read_text(encoding="utf-8"),
                           encoding="utf-8")
            runner = tmp_path / "run_fo.ps1"
            runner.write_text(
                f'. "{lib}"\n'
                "if (Test-VcoCommandPrefilter -Hook 'wait-guard' -Tools @('Bash') "
                "-Payload $env:PAYLOAD) { '1' } else { '0' }\n",
                encoding="utf-8",
            )
            env = dict(_os.environ, PAYLOAD=payload)
            r = subprocess.run([PWSH, *PWSH_BASE_FLAGS, "-NonInteractive",
                                "-File", str(runner)], env=env,
                               capture_output=True, text=True, check=True)
            assert r.stdout.strip() == "1", f"stderr={r.stderr!r}"
    finally:
        if table_kind == "unreadable" and tbl.exists():
            tbl.chmod(0o644)
