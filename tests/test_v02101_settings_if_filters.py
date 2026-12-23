# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.101 injection redesign (PLAN-V02101 §C1/C2/C3/C4/C6) — settings
registrations for the Wave-2 surfaces.

Asserts, on BOTH ``templates/settings.json.{linux,windows}.template``:

* the Bash PreToolUse entry is ONE handler (``timeout`` 10, no ``if``) —
  v0.2.101–v0.2.109 shipped the §C1 ``if``-filtered group (one handler per
  verb rule), and Claude Code started one process per matching rule; the
  zero-Python prefilter now lives in the hook
  (``tests/test_v02110_hook_prefilter.py`` pins it against the classifier's
  verb tables, both directions);
* Read gets a NEW PostToolUse registration (``read-context-inject``, no
  ``if`` — §C2) with ``timeout`` 10, ABOVE the router's 6 s inner budget
  (``VCO_INJECT_BUDGET_S``; the kickoff probe's root cause was a 3 s settings timeout under a 4 s
  inner bound under a 4.7-11.6 s cold CLI);
* Grep gets a NEW PreToolUse registration (``grep-context-inject``, §C6 —
  no ``if``: a pattern shape is not a path glob);
* Agent|Task gets a NEW PreToolUse registration (``agent-brief-kg-inject`,
  §C4) with ``timeout`` 10 (the measured 12 s manual run vs the old 5 s
  SubagentStart timeout; the router still cuts the search at its 6 s
  inner budget and the query cache makes retries ~ms);
* Write gets a NEW PreToolUse registration beside Edit
  (``pre-write-context-inject``, §C3), ``if: "Write(*)"`` mirroring the
  Edit entry's ``if: "Edit(*)"``;
* linux == windows modulo the shell flavour of each ``command``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = REPO_ROOT / "templates"
LINUX = TEMPLATES / "settings.json.linux.template"
WINDOWS = TEMPLATES / "settings.json.windows.template"


from vco_lib.hooks_settings import hook_command_text  # noqa: E402


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _groups(doc: dict, event: str) -> list[dict]:
    return list(doc.get("hooks", {}).get(event, []))


def _hook_basenames(entry: dict) -> list[str]:
    """The hook FILE basenames a group registers, in order."""
    out = []
    for h in entry.get("hooks", []):
        cmd = hook_command_text(h)
        m = re.search(r"([A-Za-z0-9_-]+\.(?:sh|ps1))", cmd)
        out.append(m.group(1) if m else cmd)
    return out


def _find_group(doc: dict, event: str, hook_stem: str) -> dict | None:
    """The first group on `event` registering a hook whose file stem matches."""
    for g in _groups(doc, event):
        for name in _hook_basenames(g):
            if re.sub(r"\.(sh|ps1)$", "", name) == hook_stem:
                return g
    return None


@pytest.mark.parametrize("tpl", [LINUX, WINDOWS], ids=["linux", "windows"])
class TestSettingsRegistrations:
    def test_templates_parse_as_json(self, tpl: Path) -> None:
        _load(tpl)  # red on the base tree: raises or assertions below fail

    # --- §C1: the Bash registration (ONE handler since v0.2.110) ----------

    def test_bash_pretooluse_is_one_handler(self, tpl: Path) -> None:
        """v0.2.110: the §C1 if-group (one handler per verb rule) became ONE
        handler with no `if` — Claude Code started one process per matching
        rule. The zero-Python prefilter moved into the hook itself
        (_lib/command-prefilter.{sh,ps1}, pinned by
        tests/test_v02110_hook_prefilter.py)."""
        doc = _load(tpl)
        hooks = [h for g in _groups(doc, "PreToolUse")
                 if g.get("matcher") == "Bash|PowerShell"
                 for h in g["hooks"]
                 if "pre-bash-context-inject" in hook_command_text(h)]
        assert len(hooks) == 1, "pre-bash-context-inject is registered once"
        (h,) = hooks
        # SF-1 (wave-2 GLM review): 10, ABOVE the router's 6 s inner budget
        # (VCO_INJECT_BUDGET_S) plus startup: the ROUTER decides when to
        # stop, never the harness.
        assert h.get("timeout") == 10
        assert h.get("type") == "command"
        assert "if" not in h, "an if rule per verb is what started N processes"

    def test_pre_bash_is_registered_nowhere_else(self, tpl: Path) -> None:
        doc = _load(tpl)
        n = sum(1 for groups in doc.get("hooks", {}).values() for g in groups
                for h in g["hooks"]
                if "pre-bash-context-inject" in hook_command_text(h))
        assert n == 1

    # --- §C2: Read on PostToolUse -----------------------------------------

    def test_read_posttooluse_registration(self, tpl: Path) -> None:
        doc = _load(tpl)
        g = _find_group(doc, "PostToolUse", "read-context-inject")
        assert g is not None, "Read PostToolUse group missing (§C2)"
        assert g.get("matcher") == "Read"
        (h,) = g["hooks"]
        assert h.get("timeout") == 10, (
            "Read must sit ABOVE the router's 6 s inner budget (kickoff probe: "
            "the 3 s timeout was the zero-injection root cause)")
        assert not h.get("if"), "§C2: no if — code-vs-docs is a content decision"

    # --- §C6: Grep on PreToolUse ------------------------------------------

    def test_grep_pretooluse_registration(self, tpl: Path) -> None:
        doc = _load(tpl)
        g = _find_group(doc, "PreToolUse", "grep-context-inject")
        assert g is not None, "Grep PreToolUse group missing (§C6)"
        assert g.get("matcher") == "Grep"
        (h,) = g["hooks"]
        assert h.get("timeout") == 10, "SF-1: above the router's 6 s inner budget"
        assert not h.get("if"), "§C6: no if — a pattern shape is not a path glob"

    # --- §C4: Agent|Task on PreToolUse ------------------------------------

    def test_agent_pretooluse_registration(self, tpl: Path) -> None:
        doc = _load(tpl)
        g = _find_group(doc, "PreToolUse", "agent-brief-kg-inject")
        assert g is not None, "Agent PreToolUse group missing (§C4)"
        assert g.get("matcher") == "Agent|Task"
        (h,) = g["hooks"]
        assert h.get("timeout") == 10, (
            "§C4: timeout 10 — above the router's 6 s inner budget")

    # --- §C3: Write beside Edit -------------------------------------------

    def test_write_pretooluse_registration(self, tpl: Path) -> None:
        doc = _load(tpl)
        g = _find_group(doc, "PreToolUse", "pre-write-context-inject")
        assert g is not None, "Write PreToolUse group missing (§C3)"
        assert g.get("matcher") == "Write"
        (h,) = g["hooks"]
        assert h.get("timeout") == 10, "SF-1: above the router's 6 s inner budget"
        assert h.get("if") == "Write(*)", (
            "the Write entry mirrors the Edit entry's if: Edit(*) shape")

    # --- SF-1 (wave-2 review): the full injection-timeout ladder ------------

    def test_edit_registration_raised_above_router_budget(self, tpl: Path) -> None:
        """SF-1 named Bash/Edit/Write/Grep; the Edit entry is asserted here
        (Bash/Write/Grep are pinned in their own rows above)."""
        doc = _load(tpl)
        g = _find_group(doc, "PreToolUse", "pre-edit-context-inject")
        assert g is not None
        (h,) = g["hooks"]
        assert h.get("timeout") == 10, (
            "an 8 s timeout leaves no startup headroom over the router's 6 s "
            "inner budget — cold runs get harness-killed and silently lose "
            "injections (§9 root cause)")

    def test_every_injection_surface_sits_above_the_router_budget(self, tpl: Path) -> None:
        """The ladder invariant, stated once for ALL injection surfaces: every
        registration that spawns the router must carry a timeout strictly
        greater than the router's VCO_INJECT_BUDGET_S default (6, read from
        the router source below) — the router bounds itself; the harness must
        never be the killer."""
        router = (REPO_ROOT / "claude_mcp_servers" / "scripts" /
                  "hook_context_router.py").read_text(encoding="utf-8")
        m = re.search(
            # v0.2.102 W6-R5FIX: read through the one env_float reader.
            r'\benv_float\("VCO_INJECT_BUDGET_S", ([0-9.]+)[,)]', router)
        assert m, "router budget default not found"
        budget = float(m.group(1))
        #: The router-spawning surfaces only — `diff-context-inject`
        #: (UserPromptSubmit) is a legacy hook that never runs the router and
        #: is deliberately out of scope.
        router_hooks = ("pre-bash-context-inject", "pre-edit-context-inject",
                        "pre-write-context-inject", "read-context-inject",
                        "grep-context-inject", "agent-brief-kg-inject")
        doc = _load(tpl)
        seen = 0
        for event, groups in doc.get("hooks", {}).items():
            for g in groups:
                for h in g.get("hooks", []):
                    cmd = hook_command_text(h)
                    if any(name in cmd for name in router_hooks):
                        seen += 1
                        assert h.get("timeout", 0) > budget, (
                            f"{event}/{g.get('matcher')}: injection hook at "
                            f"timeout {h.get('timeout')} is not above the "
                            f"router's {budget} s inner budget (SF-1)")
        assert seen >= len(router_hooks), "the sweep must cover every surface"

    # --- SF-3 (wave-2 review): the git-log word ------------------------------

    def test_git_log_reaches_the_hook(self, tpl: Path) -> None:
        """The classifier reads `git log` as READ intent; without a way in,
        that branch was unreachable and long `git log` commands produced no
        bash_task state file / pre_bash outcome event. v0.2.110: the way in
        is the prefilter table (was the `Bash(git log*)` if rule)."""
        from vco_lib.hook_prefilter import may_match, spellings_by_hook
        words = spellings_by_hook()["pre-bash-context-inject"]
        assert "git log*" in words
        assert may_match(words, "git log --oneline -5")

    # --- §C5: the SubagentStart snapshot hook stays registered -------------

    def test_subagent_start_snapshot_still_registered(self, tpl: Path) -> None:
        """The V52-L.1 snapshot hook keeps its SubagentStart slot (the
        SubagentStop reconciler depends on it). The filename was KEPT
        (rename would strand six out-of-lane test references; the §C5
        fallback — fix the header, keep the name — is the shipped shape)."""
        doc = _load(tpl)
        names = []
        for g in _groups(doc, "SubagentStart"):
            names.extend(_hook_basenames(g))
        assert any("subagent-start-kg-inject" in n for n in names)


# v0.2.110: TestIfRulesMatchClassifier (the if rules == the classifier's verb
# tables, both directions) is superseded by
# tests/test_v02110_hook_prefilter.py::test_every_classifier_verb_reaches_the_table_and_back
# — the verbs now live in the committed prefilter table, not in if rules.


@pytest.mark.parametrize("tpl", [LINUX, WINDOWS], ids=["linux", "windows"])
@pytest.mark.parametrize("cmd", [
    "echo 'x = 1' > vco_lib/packs.py",
    "echo hi >> docs/notes.md",
    "printf '%s\\n' a > vco_lib/packs.py",
])
def test_redirect_writes_reach_the_hook(tpl: Path, cmd: str) -> None:
    """W6-Z3: a redirect write that STARTS with ``echo``/``printf`` — the
    commonest Bash write — passes the hook's prefilter (v0.2.110; was an
    ``if`` rule) AND classifies EDIT, so the hook runs and answers."""
    from vco_lib.hook_prefilter import may_match, spellings_by_hook
    from vco_lib.inject_intent import classify_bash
    assert any("pre-bash-context-inject" in hook_command_text(h)
               for g in _groups(_load(tpl), "PreToolUse") for h in g["hooks"])
    assert may_match(spellings_by_hook()["pre-bash-context-inject"], cmd)
    assert classify_bash(cmd).intent == "EDIT"


@pytest.mark.parametrize("cmd", ["echo hi", "printf 'done\\n'", "echo $PATH",
                                 "echo hi > /dev/null", "echo hi 2>&1"])
def test_echo_printf_without_a_file_target_stay_mechanical(cmd: str) -> None:
    """The ``echo`` / ``printf`` prefilter words let the hook run for
    every echo, but one with no file target classifies MECHANICAL — no
    query, no producer spawn, no injection (the same contract as ``cd``)."""
    from vco_lib.inject_intent import classify_bash
    bi = classify_bash(cmd)
    assert bi.intent == "MECHANICAL" and not bi.targets, bi

def test_cd_rule_stays_cheap_cd_alone_is_mechanical() -> None:
    """The ``cd`` prefilter word must not turn navigation into injection:
    ``cd /tmp && ls`` has no read/edit/search segment, classifies
    MECHANICAL and produces no query, no producer spawn, no RL event —
    the router's contract for MECHANICAL commands."""
    from vco_lib.inject_intent import classify_bash
    assert classify_bash("cd /tmp && ls").intent == "MECHANICAL"


class TestLinuxWindowsParity:
    def test_hook_structure_identical_modulo_shell(self) -> None:
        """(event, matcher, hook-stem, timeout, if) tuples must match across
        the two templates; only the command's shell + suffix differ."""
        def _stem(name: str) -> str:
            return re.sub(r"\.(sh|ps1)$", "", name)

        def _sig(doc: dict) -> list[tuple]:
            sig = []
            for event, groups in doc.get("hooks", {}).items():
                for g in groups:
                    for h in g.get("hooks", []):
                        sig.append((event, g.get("matcher"),
                                    tuple(_stem(n) for n in _hook_basenames(g)),
                                    h.get("timeout"), h.get("if"),
                                    h.get("async", False)))
            return sig

        assert _sig(_load(LINUX)) == _sig(_load(WINDOWS)), (
            "linux and windows settings templates diverge beyond the shell "
            "flavour of each command")

    def test_linux_commands_use_bash_windows_use_powershell(self) -> None:
        for doc, needle, other in (
            (_load(LINUX), 'bash "', "powershell"),
            (_load(WINDOWS), "powershell", 'bash "'),
        ):
            for groups in doc.get("hooks", {}).values():
                for g in groups:
                    for h in g.get("hooks", []):
                        assert needle in h.get("command", "")
                        assert other not in h.get("command", "")
