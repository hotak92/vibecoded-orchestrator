# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 (lane HOOKS) — ONE process per hook per tool call, and timeouts
long enough for a cold PowerShell under load.

Measured on a Windows 11 machine (VCO 0.2.106, 5,177 tool calls): one Bash
call started 53–56 hook processes (29 pre-bash-context-inject + 21
wait-guard handlers, each an ``if`` rule, plus the rest), and the harness
cancelled the security hook ``pre-tool-use`` on 58 % of the calls at its 3 s
timeout. Pinned here, on BOTH settings templates:

* every hook script is registered at most once per event + matcher, and a
  Bash / PowerShell tool call starts each hook at most once;
* the new timeouts (one place, with the rationale beside each value);
* an existing install's file (the v0.2.109 and v0.2.100 templates as user
  files) is reshaped by the ordinary bundle-update merge into exactly the
  new template — no duplicate, no leftover ``if`` rule;
* the budget each instrumented hook hands its timing helper, and
  pre-tool-use's own ``VCO_PRE_TOOL_USE_TIMEOUT_S`` default, equal the
  registered timeout.
"""
from __future__ import annotations

import collections
import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = REPO_ROOT / "templates"
HOOKS = TEMPLATES / "hooks"
LINUX = TEMPLATES / "settings.json.linux.template"
WINDOWS = TEMPLATES / "settings.json.windows.template"
FIXTURES = REPO_ROOT / "tests" / "fixtures"

#: stem -> the timeout (s) of EVERY registration of that hook. Rationale:
#: * 15 s — guards whose cancellation means an UNCHECKED action
#:   (pre-tool-use: SSRF guard, shell-injection scan, Build Anchor;
#:   lean-ctx-rewrite: the kill guard's runtime layer; pre-vercel-token-guard;
#:   wait-guard). Alone they answer in well under 1 s (pre-tool-use 305 ms
#:   median, 2.4 s max on the measured PC); cancelled runs had run 4–9 s
#:   (medians) under load. A long ceiling costs nothing when the hook is fast.
#: * 10 s — prompt-time and session-start helpers measured at 1 s cold and
#:   cancelled at 2–4 s (user-prompt-submit-reminder, agent-skill-keyword-
#:   suggest, diff-context-inject, kg-update-nudge, context-size-check).
#: * 30 s — the context-injection hooks (owner 2026-12-23, v0.2.113): killed
#:   at 8–10 s on a busy machine, where the router's 5 s query-slot wait and a
#:   slow interpreter start add up. Never lower any of these.
EXPECTED_TIMEOUTS = {
    "pre-tool-use": 15,
    "lean-ctx-rewrite": 15,
    "pre-vercel-token-guard": 15,
    "wait-guard": 15,
    "user-prompt-submit-reminder": 10,
    "agent-skill-keyword-suggest": 10,
    "diff-context-inject": 10,
    "kg-update-nudge": 10,
    "context-size-check": 10,
    "pre-bash-context-inject": 30,
    "prompt-context-inject": 30,
    "pre-edit-context-inject": 30,
    "pre-write-context-inject": 30,
    "grep-context-inject": 30,
    "agent-brief-kg-inject": 30,
}

#: The hooks instrumented with _lib/hook-timing.{sh,ps1}.
TIMED = sorted(EXPECTED_TIMEOUTS)


from vco_lib.hooks_settings import hook_command_text  # noqa: E402


def _load(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def _stem(h: dict | str) -> str:
    cmd = hook_command_text(h)
    m = re.search(r"\.claude/hooks/([A-Za-z0-9_-]+)\.(?:sh|ps1)", cmd)
    assert m, cmd
    return m.group(1)


def _registrations(doc: dict):
    for event, groups in doc["hooks"].items():
        for g in groups:
            for h in g["hooks"]:
                yield event, g.get("matcher") or "", h


def _matches(matcher: str, tool: str) -> bool:
    if matcher in ("", "*"):
        return True
    return re.fullmatch(f"(?:{matcher})", tool) is not None


@pytest.mark.parametrize("tpl", [LINUX, WINDOWS], ids=["linux", "windows"])
class TestOneProcessPerHook:
    def test_each_script_at_most_once_per_event_and_matcher(self, tpl):
        cnt = collections.Counter(
            (ev, m, _stem(h)) for ev, m, h in _registrations(_load(tpl)))
        dups = {k: v for k, v in cnt.items() if v > 1}
        assert not dups, f"registered more than once: {dups}"

    @pytest.mark.parametrize("tool", ["Bash", "PowerShell", "Read", "Edit",
                                      "Write", "Grep", "Agent", "WebFetch"])
    def test_a_tool_call_starts_each_hook_at_most_once(self, tpl, tool):
        cnt = collections.Counter(
            _stem(h) for ev, m, h in _registrations(_load(tpl))
            if ev == "PreToolUse" and _matches(m, tool))
        assert all(v == 1 for v in cnt.values()), cnt

    def test_no_if_rule_left_on_the_collapsed_groups(self, tpl):
        for ev, m, h in _registrations(_load(tpl)):
            if _stem(h) in ("pre-bash-context-inject", "wait-guard") \
                    and m != "Read":
                assert "if" not in h, (ev, m, h)

    def test_bash_call_hook_count(self, tpl):
        """The measured call started 53–56 processes; it now starts one per
        hook registered for Bash (5)."""
        stems = sorted(_stem(h) for ev, m, h in _registrations(_load(tpl))
                       if ev == "PreToolUse" and _matches(m, "Bash"))
        assert stems == sorted(["pre-vercel-token-guard", "lean-ctx-rewrite",
                                "pre-bash-context-inject", "wait-guard",
                                "pre-tool-use"])

    def test_timeouts(self, tpl):
        for ev, m, h in _registrations(_load(tpl)):
            stem = _stem(h)
            if stem in EXPECTED_TIMEOUTS:
                assert h.get("timeout") == EXPECTED_TIMEOUTS[stem], (ev, m, stem)


def test_linux_and_windows_register_the_same_shape():
    def sig(doc):
        return [(ev, m, _stem(h), h.get("timeout"), h.get("if"))
                for ev, m, h in _registrations(doc)]
    assert sig(_load(LINUX)) == sig(_load(WINDOWS))


# ── an existing install reaches the new shape through the ordinary merge ──

@pytest.mark.parametrize("os_", ["linux", "windows"])
@pytest.mark.parametrize("release", ["settings_templates_v0.2.109",
                                     "settings_templates_v0.2.100"])
def test_bundle_update_reshapes_an_installed_file(os_, release):
    from vco_lib.settings_merge import smart_merge_settings

    user = _load(FIXTURES / release / f"{os_}.json")
    tpl = _load(LINUX if os_ == "linux" else WINDOWS)
    merged = smart_merge_settings(user, tpl)

    def sig(doc):
        return sorted((ev, m, hook_command_text(h), h.get("timeout"), h.get("if"))
                      for ev, m, h in _registrations(doc))
    assert sig(merged) == sig(tpl)


def test_reshape_rows_are_live():
    """Every v0.2.110 row names a script the template still ships under the
    row's matcher, with a DIFFERENT shape (else the row reshapes nothing)."""
    from vco_lib.hook_retirements import PRIOR_SHIPPED_SHAPES

    rows = [r for r in PRIOR_SHIPPED_SHAPES if r.retired_in == "v0.2.110"]
    assert rows
    for tpl in (LINUX, WINDOWS):
        doc = _load(tpl)
        for r in rows:
            if not r.target.endswith(".sh" if tpl is LINUX else ".ps1"):
                continue
            shipped = [h for ev, m, h in _registrations(doc)
                       if ev == r.event and m == r.matcher
                       and f"/{r.target}" in hook_command_text(h)]
            assert shipped, r
            for h in shipped:
                assert not r.matches(r.event, r.matcher, h), (r, h)


def test_a_user_tuned_rule_handler_is_kept():
    """A rule handler the user changed (here: its timeout) is theirs: the
    merge keeps it byte-for-byte and appends no second copy of the script
    beside it (the merge's user-wins rule for a registration it did not
    ship — the bundle update reports nothing to reshape there)."""
    from vco_lib.settings_merge import smart_merge_settings

    tpl = _load(LINUX)
    cmd = 'bash "${CLAUDE_PROJECT_DIR:-.}/.claude/hooks/pre-bash-context-inject.sh"'
    user = {"hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [
        {"type": "command", "command": cmd, "timeout": 30, "if": "Bash(cat *)"}]}]}}
    merged = smart_merge_settings(user, tpl)
    hs = [h for ev, m, h in _registrations(merged)
          if ev == "PreToolUse" and "pre-bash-context-inject" in h["command"]]
    assert hs == [{"type": "command", "command": cmd, "timeout": 30,
                   "if": "Bash(cat *)"}]


# ── the scripts agree with the registrations ──────────────────────────────

@pytest.mark.parametrize("stem", TIMED)
def test_timing_budget_matches_the_registered_timeout(stem):
    want = EXPECTED_TIMEOUTS[stem]
    sh = (HOOKS / f"{stem}.sh").read_text(encoding="utf-8")
    ps = (HOOKS / f"{stem}.ps1").read_text(encoding="utf-8-sig")
    assert re.findall(rf"vco_hook_timing_begin {re.escape(stem)} (\d+)", sh) == [str(want)]
    assert re.findall(rf"Start-VcoHookTiming -Hook '{re.escape(stem)}' -BudgetS (\d+)",
                      ps) == [str(want)]
    # The .ps1 ends the timing on every exit path.
    assert re.search(r"\} finally \{\s*if \(Get-Command Complete-VcoHookTiming", ps)


def test_pre_tool_use_budget_default_matches_its_registration():
    want = EXPECTED_TIMEOUTS["pre-tool-use"]
    sh = (HOOKS / "pre-tool-use.sh").read_text(encoding="utf-8")
    ps = (HOOKS / "pre-tool-use.ps1").read_text(encoding="utf-8-sig")
    assert set(re.findall(r"_PTU_BUDGET_S=(\d+)", sh)) == {str(want)}
    m = re.search(r"function Get-PtuBudgetS.*?\n\}", ps, re.S)
    assert m and re.findall(r"return (\d+)", m.group(0))[-1] == str(want)
