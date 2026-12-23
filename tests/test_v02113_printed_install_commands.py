"""v0.2.113 (A-087): every ``install.py …`` command VCO prints or documents is
accepted by install.py's own parser. ``python install.py --update --force`` was
advertised in four places and exited 2 (ambiguous prefix)."""
from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

_SUFFIXES = {".md", ".py", ".rs", ".sh", ".ps1", ".bat", ".command", ".svelte", ".ts", ".toml",
             ".template", ".yml"}
#: History (a removed flag is quoted there) and tests.
_SKIP = ("CHANGELOG.md", "tests/", "launcher/node_modules/")
_COMMAND = re.compile(r"install\.py[\"']?((?:[ \t]+[^\s`]+)+)")
_PLACEHOLDER = re.compile(r"[<{$…%]|^[A-Z_=]+$|\.\.\.")


class _Built(Exception):
    pass


@pytest.fixture(scope="module")
def parser() -> argparse.ArgumentParser:
    import install

    seen: list[argparse.ArgumentParser] = []

    def capture(self, *_a, **_k):
        seen.append(self)
        raise _Built

    patch = pytest.MonkeyPatch()
    try:
        patch.setattr(argparse.ArgumentParser, "parse_args", capture)
        patch.setattr(sys, "argv", ["install.py"])
        with pytest.raises(_Built):
            install.main()
    finally:
        patch.undo()
    return seen[0]


def _argv(tail: str, parser: argparse.ArgumentParser) -> list[str]:
    """The flags (and their values) that directly follow ``install.py``."""
    known = parser._option_string_actions
    tail = tail.replace("\\n", " ")
    try:
        tokens = shlex.split(tail, comments=True)
    except ValueError:  # an apostrophe of the surrounding prose
        tokens = tail.split()
    tokens = [t.strip("\"'") for t in tokens]
    argv: list[str] = []
    while tokens and re.match(r"--[a-z]", tokens[0]):
        flag, eq, value = tokens.pop(0).partition("=")
        # Only the leading flag: prose or markup may follow it (`--update</code>`).
        flag = re.findall(r"^--[a-z0-9-]*[a-z0-9]", flag)[0]
        argv.append(flag)
        action = known.get(flag)
        if action is None or action.nargs == 0:
            continue
        if not eq:
            value = tokens.pop(0) if tokens else ""
        value = value.rstrip(".,;:)]\\").split("|")[0]  # `a|b` documents a choice
        if not value or _PLACEHOLDER.search(value) or value.startswith("--"):
            value = next(iter(action.choices or ["1"]))
        argv.append(value)
    return argv


def _printed() -> list[tuple[str, str]]:
    names = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True,
                           encoding="utf-8", check=True).stdout.splitlines()
    out = []
    for name in names:
        if name.startswith(_SKIP) or Path(name).suffix not in _SUFFIXES:
            continue
        text = (REPO / name).read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            out += [(f"{name}:{number}", m.group(1)) for m in _COMMAND.finditer(line)]
    return out


def _accepted(argv: list[str], parser: argparse.ArgumentParser) -> bool:
    if any(a.startswith("--") and a not in parser._option_string_actions and a != "--help"
           for a in argv):
        return False  # argparse would take a unique abbreviation; a shipped text spells it out
    if "--help" in argv:
        return True
    try:
        parser.parse_args(argv)
    except SystemExit:
        return False
    return True


def test_every_printed_install_command_parses(parser) -> None:
    commands = [(where, _argv(tail, parser)) for where, tail in _printed()]
    commands = [(where, argv) for where, argv in commands if argv]
    assert len(commands) > 400, "the scan no longer finds the printed commands"
    bad = [f"{where}: {' '.join(argv)}" for where, argv in commands
           if not _accepted(argv, parser)]
    assert not bad, "install.py refuses these commands:\n" + "\n".join(bad)


def test_the_check_refuses_the_command_that_was_advertised(parser) -> None:
    assert not _accepted(_argv(" --update --force", parser), parser)


def test_no_text_names_update_force_as_an_install_run() -> None:
    from vco_lib import bundle_staleness, deferral_report

    assert "--force" not in deferral_report._reminder_block()
    assert "--force" not in dict(bundle_staleness.UNKNOWN_REASON_REMEDIES)["manifest_unparseable"]
    install = (REPO / "install.py").read_text(encoding="utf-8")
    assert not re.search(r"--update --force(?![-\w])", install)
