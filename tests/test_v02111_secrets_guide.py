# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ``{{SECRETS_GUIDE}}`` renderer — vco_lib/secrets_guide.py.

The defect this pins (2026-12-07): an agent in a USER project ran
``vct list --project <P>`` / ``vct exec`` for keys the owner had added in the
launcher GUI and concluded "secret not found". Those keys live in the OS
keychain and are served by vct-hub; the ``vct`` CLI reads only the file store.
``templates/CLAUDE.md.template`` — rendered into every user project's
CLAUDE.md — carried no secrets guidance at all; only the orchestrator root's
own file did.

The guide is ONE home (``vco_lib/secrets_guide.py``), reached by both
templates through the materializer registry, exactly like the model grid.

Every command the guide prints is shipped code, so each is verified here:
the paths it names exist in the orchestrator root, the commands pass the
PreToolUse scanner that the guide says blocks the env-scraping ones, and the
exit codes are read from the resolver SCRIPTS — never restated in this file.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from vco_lib import materialize, project_templates, rendered_root_files as rrf

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = REPO_ROOT / "templates"
PROJECT_TEMPLATE = TEMPLATES / "CLAUDE.md.template"
ROOT_TEMPLATE = TEMPLATES / "ORCHESTRATOR-CLAUDE.md.template"
RESOLVER_SH = TEMPLATES / "scripts" / "vct_secrets_resolve.sh"
RESOLVER_PS1 = TEMPLATES / "scripts" / "vct_secrets_resolve.ps1"
GATE = REPO_ROOT / "scripts" / "check-pre-tag-privacy.sh"

KEY = "SECRETS_GUIDE"
HEADING = "## Secrets — read BEFORE any credential-bearing operation"

#: The upper bound of "good but not overly long" (owner, 2026-12-07). Source
#: lines, blank ones included.
MAX_GUIDE_LINES = 18


def _guide() -> str:
    from vco_lib import secrets_guide

    return secrets_guide.render_guide(orchestrator_root="/opt/vco",
                                      venv_python="/opt/vco/.venv/bin/python")


def _context(tmp_path: Path, os_name: str = "Linux") -> materialize.MaterializeContext:
    """A context that touches no machine state: a launcher.db path that does
    not exist, a temp home."""
    return materialize.MaterializeContext(
        REPO_ROOT, tmp_path / "project", project_name="Proj", os_name=os_name,
        home=tmp_path, db_path=tmp_path / "no-launcher.db")


def _render_project(tmp_path: Path) -> str:
    return project_templates.render_project_template(
        PROJECT_TEMPLATE.read_text(encoding="utf-8"), label="CLAUDE.md",
        folder=tmp_path / "project", orchestrator_root=REPO_ROOT,
        project_name="Proj", active_modules=set(), context=_context(tmp_path))


def _render_root(tmp_path: Path) -> materialize.RenderResult:
    entry = next(e for e in rrf.entries() if e.path == "CLAUDE.md")
    return rrf._render_template_text(
        REPO_ROOT, entry, ROOT_TEMPLATE.read_text(encoding="utf-8"),
        context=_context(tmp_path, "Darwin"), active=frozenset())


# ---------------------------------------------------------------------------
# One home, two consumers
# ---------------------------------------------------------------------------


class TestOneHome:
    def test_registry_exposes_the_key(self):
        assert KEY in materialize.REGISTRY
        assert KEY in materialize.GLOBAL_KEYS
        assert materialize.REGISTRY[KEY].resolver is not None

    def test_the_guide_is_the_section_and_holds_no_placeholder(self):
        guide = _guide()
        assert guide.startswith(HEADING)
        assert not materialize.PLACEHOLDER_RE.findall(guide), (
            "a placeholder token inside the value would survive the single-pass render")
        lines = guide.strip().splitlines()
        assert len(lines) <= MAX_GUIDE_LINES, f"{len(lines)} lines:\n{guide}"

    def test_the_guide_carries_the_machine_paths_it_was_given(self):
        guide = _guide()
        assert ("VALUE=$(/opt/vco/templates/scripts/vct_secrets_resolve.sh "
                "<project-folder> <KEY>)") in guide
        assert "/opt/vco/tools/vct-secrets/vct" in guide
        assert "`/opt/vco/.venv/bin/python`" in guide

    def test_neither_template_carries_a_hand_copy(self):
        """The heading lives in the module ONLY: a second copy in a template
        is the drift this change removed."""
        for path in (PROJECT_TEMPLATE, ROOT_TEMPLATE):
            assert HEADING not in path.read_text(encoding="utf-8"), path
            assert "Never scrape the environment" not in path.read_text(encoding="utf-8"), path


class TestProjectTemplate:
    def test_the_token_sits_inside_the_managed_region(self, tmp_path):
        """Only the managed body is re-rendered on update, so a token outside
        the markers would never reach an existing project."""
        raw = PROJECT_TEMPLATE.read_text(encoding="utf-8")
        from vco_lib import deferral_report

        open_at = raw.index(deferral_report.MANAGED_REGION_OPEN)
        close_at = raw.index("<!-- <<<VCO_MANAGED<<< -->")
        at = raw.index("{{" + KEY + "}}")
        assert open_at < at < close_at

    def test_a_fresh_render_contains_the_section(self, tmp_path):
        text = _render_project(tmp_path)
        assert HEADING in text
        assert "{{" + KEY + "}}" not in text
        for phrase in ("exact key name", "vct list --project <NAME>",
                       "OS keychain", "injection", "If the resolver exits"):
            assert phrase in text, phrase

    def test_every_path_the_section_names_exists_in_the_orchestrator_root(self, tmp_path):
        """A printed command is shipped code: resolve what the render printed
        against the real tree."""
        section = _secrets_section(_render_project(tmp_path))
        resolver = re.findall(r"`VALUE=\$\(([^`\n]*templates/scripts/vct_secrets_resolve\.sh)"
                              r" <project-folder> <KEY>\)`", section)
        assert len(resolver) == 1, section
        sh = Path(resolver[0])
        assert sh == RESOLVER_SH, sh
        assert sh.is_file(), sh
        assert sh.with_suffix(".ps1").is_file(), sh.with_suffix(".ps1")
        vct = re.findall(r"`([^`\n]*tools/vct-secrets/vct)`", section)
        assert len(vct) == 1 and Path(vct[0]).is_file(), vct


class TestRootTemplate:
    def test_the_root_file_may_use_the_key(self):
        entry = next(e for e in rrf.entries() if e.path == "CLAUDE.md")
        assert KEY in entry.substitutions
        assert "{{" + KEY + "}}" in ROOT_TEMPLATE.read_text(encoding="utf-8")

    def test_the_rendered_root_file_opens_its_secrets_section_with_the_guide(self, tmp_path):
        result = _render_root(tmp_path)
        assert result.unresolved == (), result.unresolved
        assert result.text.count(HEADING) == 1
        guide = _guide()
        opening = guide.splitlines()[2]  # the first paragraph under the heading
        assert opening in result.text


# ---------------------------------------------------------------------------
# The exit codes: read from the scripts, never restated here
# ---------------------------------------------------------------------------

#: hub error code -> the word the guide's sentence for its exit code carries.
_MEANING = {
    "key_not_active": "not active",
    "key_paused": "paused",
    "keychain_locked": "locked",
    "keychain_error": "unreadable",
    "keychain_unavailable": "busy",
}


def _arm_exit_codes(text: str) -> dict:
    """``hub error code -> exit code`` from a resolver's own source: the
    ``<code>)`` (bash ``case``) or ``"<code>" {`` (PowerShell ``switch``) arm
    and the first ``return`` in it."""
    out = {}
    for label in _MEANING:
        arm = re.search(
            r'(?m)^[ \t]*(?:"' + label + r'"|' + label + r'\))[ \t]*\{?[ \t]*\r?$', text)
        assert arm, f"{label} arm not found"
        code = re.search(r"return (?:@\{ ExitCode = )?(\d+)", text[arm.end():])
        assert code, f"{label} arm has no return code"
        out[label] = int(code.group(1))
    return out


def _exit_sentence(guide: str, code: int) -> str:
    """The clause the guide devotes to one exit code: from ``**N** = `` up to
    the next ``;`` or the end of the line."""
    at = guide.index(f"**{code}** = ")
    end = re.search(r";|\n", guide[at:])
    assert end, "the exit-code sentence must be one delimited clause"
    return guide[at:at + end.start()]


class TestExitCodes:
    def test_both_scripts_agree(self):
        assert _arm_exit_codes(RESOLVER_SH.read_text(encoding="utf-8")) == \
            _arm_exit_codes(RESOLVER_PS1.read_text(encoding="utf-8"))

    @pytest.mark.parametrize("script", [RESOLVER_SH, RESOLVER_PS1],
                             ids=["sh", "ps1"])
    def test_the_guide_documents_what_the_script_returns(self, script):
        guide = _guide()
        for label, code in _arm_exit_codes(script.read_text(encoding="utf-8")).items():
            sentence = _exit_sentence(guide, code)
            assert _MEANING[label] in sentence, (
                f"{script.name} returns {code} for {label}; the guide says: {sentence!r}")

    def test_the_exit_codes_are_distinct(self):
        """3 / 6 / 7 tell an agent three different things to do; two of them
        collapsing into one number would make the guide's advice ambiguous.
        v0.2.111 (L7): exit 1 (hub unreachable) joined them, so the guide now
        documents four distinct codes."""
        codes = _arm_exit_codes(RESOLVER_SH.read_text(encoding="utf-8"))
        assert len({codes["key_not_active"], codes["keychain_locked"],
                    codes["keychain_unavailable"]}) == 3
        assert len(re.findall(r"\*\*\d+\*\* = ", _guide())) == 4

    def test_exit_one_means_hub_unreachable_per_the_resolvers(self):
        """L7: exit 1 (hub unreachable) is the most common miss, so it earns
        its own clause. The guide's **1** sentence must carry the meaning the
        resolver scripts themselves document for exit 1."""
        sentence = _exit_sentence(_guide(), 1)
        assert "unreachable" in sentence, sentence
        sh = RESOLVER_SH.read_text(encoding="utf-8")
        ps1 = RESOLVER_PS1.read_text(encoding="utf-8")
        assert "1=hub unreachable" in sh, "sh resolver exit-1 contract"
        assert re.search(r"(?m)^#\s*1\s+hub unreachable", ps1), \
            "ps1 resolver exit-1 contract"


# ---------------------------------------------------------------------------
# Printed commands are shipped code
# ---------------------------------------------------------------------------


@functools.cache
def _scanner():
    """``templates/scripts/bash_security.py`` — a script, not an installed
    module — loaded from its own file."""
    spec = importlib.util.spec_from_file_location(
        "secrets_guide_bash_security", TEMPLATES / "scripts" / "bash_security.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestPrintedCommandsPassTheHook:
    def test_the_hook_is_shipped_and_registered(self):
        """The guide says the PreToolUse hook blocks env scraping — that hook
        must be registered in both shipped settings files."""
        for name, script in (("settings.json.linux.template", "pre-tool-use.sh"),
                             ("settings.json.windows.template", "pre-tool-use.ps1")):
            hooks = json.loads((TEMPLATES / name).read_text(encoding="utf-8"))["hooks"]
            # Windows registers ``powershell.exe`` with the script in ``args``.
            commands = " ".join(" ".join([h["command"], *h.get("args", [])])
                                for group in hooks["PreToolUse"] for h in group["hooks"])
            assert script in commands, f"{name} does not register {script}"

    def test_the_env_scraping_examples_are_blocked(self):
        check = _scanner().check_command
        for cmd in ("env | grep TOKEN", "printenv MYPROJECT_API_TOKEN"):
            assert check(cmd)[0] is False, cmd

    def test_the_resolver_and_vct_commands_are_allowed(self):
        check = _scanner().check_command
        for cmd in (
            "VALUE=$(/opt/vco/templates/scripts/vct_secrets_resolve.sh /home/u/proj MYPROJECT_API_TOKEN)",
            'vct exec --project myproj --secret MYPROJECT_API_TOKEN=API_TOKEN -- gh api user',
            "vct list --project myproj",
        ):
            assert check(cmd)[0] is True, (cmd, check(cmd))

    def test_the_bare_resolver_is_refused(self):
        """v0.2.113 (A-019): it prints the value; the guide shows a capture."""
        bare = "/opt/vco/templates/scripts/vct_secrets_resolve.sh /home/u/proj K"
        assert _scanner().check_command(bare)[0] is False
        assert "never run the resolver bare" in _guide()

    def test_the_python_injection_command_is_allowed(self):
        py = ("/opt/vco/.venv/bin/python -c 'from vco_lib.agent_secrets import "
              "exec_with_secrets; exec_with_secrets([\"gh\", \"api\", \"user\"], "
              "secrets={\"MYPROJECT_API_TOKEN\": \"API_TOKEN\"}, project=\"/home/u/proj\")'")
        assert _scanner().check_command(py)[0] is True, _scanner().check_command(py)

    def test_the_powershell_resolver_call_is_allowed(self):
        ps = ("$value = & 'C:\\vco\\templates\\scripts\\vct_secrets_resolve.ps1' "
              "'C:\\proj' MYPROJECT_API_TOKEN")
        assert _scanner().check_command(ps, shell="powershell") == (True, "")


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


def _secrets_section(text: str) -> str:
    """The guide as rendered into a document: from its heading to the next
    ``## `` heading or a horizontal rule."""
    at = text.index(HEADING)
    end = re.search(r"(?m)^## |^---\s*$", text[at + len(HEADING):])
    return text[at:at + len(HEADING) + end.start()] if end else text[at:]


def _gate_name_patterns() -> list:
    """The private-NAME patterns Gate 21 enforces, READ from the gate script
    (``scripts/check-pre-tag-privacy.sh``) — never restated here, so this test
    cannot itself spell a private name and fail the gate it guards (H2).

    Two name sources in the gate, each returned as ``(regex, case_insensitive)``:
      * every ``check_pattern "<desc>" "<regex>"`` leak pattern (Track C/D
        project / marker names);
      * the ``bare_name_re="\\b(A|B|C)\\b"`` bug-reporter alternation, which
        the gate greps case-insensitively (``-i``).

    The gate's ``known_names_blocklist`` home-dir PATH patterns are deliberately
    NOT checked here: a rendered document embeds the LIVE orchestrator root
    (``/home/<user>/...`` on the author's machine, ``/home/runner/...`` in CI) —
    a runtime substitution, not a shipped literal. Home-dir path leaks are Gate
    21's job on the TRACKED tree, where the root is the ``{{ORCHESTRATOR_ROOT}}``
    placeholder; this test file itself carries no such literal (it reads the
    patterns at runtime).
    """
    src = GATE.read_text(encoding="utf-8")
    pats = []
    # Track C/D leak patterns: the SECOND quoted arg of each check_pattern call.
    for m in re.finditer(
            r'(?m)^check_pattern\s+"(?:[^"\\]|\\.)*"\s+"((?:[^"\\]|\\.)*)"', src):
        pats.append((m.group(1), False))
    # Bare bug-reporter names (the gate's -i track).
    m = re.search(r'(?m)^bare_name_re="((?:[^"\\]|\\.)*)"', src)
    assert m, "gate's bare_name_re not found — the gate's shape changed"
    pats.append((m.group(1), True))
    assert pats, "no gate name patterns extracted"
    return pats


class TestShape:
    def test_no_private_name_ships(self, tmp_path):
        """Gate 21: the rendered guide and documents carry no private name.
        The blocklist is read from the gate script, so this test tracks the
        gate as it grows and never spells a name itself (H2)."""
        texts = [_guide(), _render_project(tmp_path),
                 _secrets_section(_render_root(tmp_path).text)]
        for pattern, ci in _gate_name_patterns():
            flags = re.IGNORECASE if ci else 0
            for text in texts:
                assert not re.search(pattern, text, flags), (
                    f"Gate 21 pattern {pattern!r} matched the rendered text")

    def test_the_example_key_is_neutral_and_env_shaped(self):
        assert "MYPROJECT_API_TOKEN" in _guide()
        assert not re.search(r"\b(ghp|github_pat|ghs)_[A-Za-z0-9]{6,}", _guide())

if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
