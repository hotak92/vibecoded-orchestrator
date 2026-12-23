# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A raised shipped hook timeout reaches EVERY existing project, and a shipped
hook ends up registered once (owner, 2026-12-23).

Measured: ``pre-vercel-token-guard`` was killed at 2 s in projects whose
settings.json still said 2 although the template says 15, and the injection
hooks were killed at 8-10 s on a busy machine. The settings merge treats
``timeout`` as the user's, so a raise reaches an installed file only when the
OLD shipped shape is declared in ``hook_retirements.PRIOR_SHIPPED_SHAPES``.

``tests/fixtures/shipped_hook_shapes.json`` holds every registration shape a
release or mainline commit ever shipped (``tests/common/shipped_hook_shapes``),
so "from any earlier version" is checked shape by shape instead of by listing
the raises somebody remembered.
"""
from __future__ import annotations

import collections
import copy
import json
import re
from pathlib import Path

import pytest

from tests.common import shipped_hook_shapes as shapes
from vco_lib.hook_retirements import vco_hook_script_identity
from vco_lib.hooks_settings import hook_command_text
from vco_lib.settings_merge import smart_merge_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests" / "fixtures"
TEMPLATES = {
    "linux": REPO_ROOT / "templates" / "settings.json.linux.template",
    "windows": REPO_ROOT / "templates" / "settings.json.windows.template",
}
EXT = {"linux": "sh", "windows": "ps1"}
INJECTION_HOOKS = (
    "pre-bash-context-inject", "pre-edit-context-inject",
    "pre-write-context-inject", "grep-context-inject", "read-context-inject",
    "prompt-context-inject", "agent-brief-kg-inject",
)


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _template(os_name: str) -> dict:
    return _load(TEMPLATES[os_name])


def _old(tag: str, os_name: str) -> dict:
    return _load(FIXTURES / f"settings_templates_{tag}" / f"{os_name}.json")


def _regs(doc: dict, stem: str | None = None) -> list[tuple[str, str, dict]]:
    out = []
    for event, matcher, hook in shapes.handlers(doc):
        ident = vco_hook_script_identity(hook)
        if ident and (stem is None or ident.rsplit(".", 1)[0] == stem):
            out.append((event, matcher, hook))
    return out


def _signature(doc: dict) -> list:
    return sorted((ev, m, hook_command_text(h), h.get("timeout"), str(h.get("if")))
                  for ev, m, h in _regs(doc))


def _command(os_name: str, stem: str) -> dict:
    """The invocation keys the current template registers ``stem`` with."""
    hook = _regs(_template(os_name), stem)[0][2]
    return {k: v for k, v in hook.items() if k in ("command", "args")}


@pytest.fixture(params=sorted(TEMPLATES))
def os_name(request) -> str:
    return request.param


# ── the new bound ───────────────────────────────────────────────────────────


def test_every_injection_hook_ships_30_seconds(os_name):
    for stem in INJECTION_HOOKS:
        regs = _regs(_template(os_name), stem)
        assert [h["timeout"] for _e, _m, h in regs] == [30], stem


def test_no_shipped_timeout_was_ever_lowered():
    """Owner: "no timeouts decrease". Compared with the last release."""
    for os_name in TEMPLATES:
        now = {(e, m, vco_hook_script_identity(h)): h["timeout"]
               for e, m, h in _regs(_template(os_name))}
        for e, m, h in _regs(_old("v0.2.112", os_name)):
            assert now[(e, m, vco_hook_script_identity(h))] >= h["timeout"], (e, m, h)


def test_the_replay_claim_outlives_the_hook_timeout():
    """pre-edit's replay claim is taken over as a dead run's after its stale
    bound; under the hook's own timeout it would be stolen from a live run."""
    timeout = _regs(_template("linux"), "pre-edit-context-inject")[0][2]["timeout"]
    sh = (REPO_ROOT / "templates/hooks/pre-edit-context-inject.sh").read_text("utf-8")
    ps = (REPO_ROOT / "templates/hooks/pre-edit-context-inject.ps1").read_text("utf-8-sig")
    (a,) = re.findall(r"REPLAY_CLAIM_STALE_S=(\d+)", sh)
    (b,) = re.findall(r"\$ReplayClaimStaleS = (\d+)", ps)
    assert a == b and int(a) > timeout


# ── every shape ever shipped ends at the current timeout ────────────────────


def _live_rows() -> list[dict]:
    current = {(o, e, vco_hook_script_identity(h))
               for o in TEMPLATES for e, _m, h in _regs(_template(o))}
    return [r for r in shapes.load()
            if (r["os"], r["event"], vco_hook_script_identity(r["hook"])) in current]


def test_every_shipped_shape_reaches_the_current_timeout():
    """One settings.json per shape, holding only that registration: after the
    update the script runs under a matcher the template ships it under, and
    never with a shorter timeout than the template's."""
    rows = _live_rows()
    assert len(rows) > 300, "the fixture lost its history"
    templates = {o: _template(o) for o in TEMPLATES}
    bad = []
    for row in rows:
        ident = vco_hook_script_identity(row["hook"])
        user = {"hooks": {row["event"]: [
            {"matcher": row["matcher"], "hooks": [row["hook"]]}]}}
        merged = smart_merge_settings(user, templates[row["os"]])

        def regs(doc):
            return [(m, h) for e, m, h in _regs(doc)
                    if e == row["event"] and vco_hook_script_identity(h) == ident]

        want = {m: h["timeout"] for m, h in regs(templates[row["os"]])}
        got = regs(merged)
        for matcher, hook in got:
            if matcher not in want or hook.get("timeout", 0) < want[matcher]:
                bad.append((row["first_seen"], row["os"], row["event"],
                            row["matcher"], row["hook"], "->", matcher, hook))
        if not got:
            bad.append((row["first_seen"], "lost", row))
    assert not bad, "\n".join(map(str, bad))


def test_the_fixture_holds_the_current_templates():
    """A registration change must be recorded, or the NEXT raise would have no
    record of the value it replaces."""
    known = {shapes.key_of(r) for r in shapes.load()}
    missing = [r for r in shapes.current() if shapes.key_of(r) not in known]
    assert missing == [], "run: python -m tests.common.shipped_hook_shapes"


def test_the_fixture_matches_the_release_tags():
    tags = shapes.release_tags()
    if "v0.1.6" not in tags or "v0.2.112" not in tags:
        pytest.skip("release tags not in this clone")
    known = {shapes.key_of(r) for r in shapes.load()}
    missing = [r for r in shapes.collect() if shapes.key_of(r) not in known]
    assert missing == [], "run: python -m tests.common.shipped_hook_shapes"


# ── whole files, on disk, through the bundle engine ─────────────────────────


@pytest.fixture
def bundle(tmp_path, monkeypatch, os_name):
    """``update(settings) -> (settings after, result)``: the ordinary bundle
    update of a project whose settings.json is ``settings``, with the REAL
    settings templates of the chosen OS."""
    from tests.test_install_bundle import _make_fake_orchestrator

    from vco_lib import bundle_settings_io, claude_cli, project_init

    # The Windows template is exec form; without this the update asks the
    # machine's own `claude --version`.
    monkeypatch.setattr(claude_cli, "probe_claude_version", lambda *a, **k: "2.1.355")
    orch, proj = tmp_path / "orchestrator", tmp_path / "project"
    orch.mkdir()
    proj.mkdir()
    _make_fake_orchestrator(orch)
    for path in TEMPLATES.values():
        (orch / "templates" / path.name).write_bytes(path.read_bytes())

    def pick(root):
        return Path(root) / "templates" / TEMPLATES[os_name].name

    monkeypatch.setattr(bundle_settings_io, "settings_template_path", pick)
    monkeypatch.setattr(project_init, "_settings_template_path", pick)

    target = proj / ".claude" / "settings.json"

    def update(settings: dict | None):
        if settings is not None:
            target.parent.mkdir(exist_ok=True)
            target.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        result = project_init.install_project_bundle(
            proj, orchestrator_root=orch, update_mode=settings is not None)
        assert result["errors"] == []
        return _load(target), result

    return update


@pytest.mark.parametrize("tag", ["v0.1.6", "v0.2.79", "v0.2.100", "v0.2.109", "v0.2.112"])
def test_a_real_update_brings_an_old_project_to_the_current_registrations(
        bundle, os_name, tag):
    after, _ = bundle(_old(tag, os_name))
    want = _signature(_template(os_name))
    assert _signature(after) == want
    again, _ = bundle(after)
    assert again == after, "a second update must change nothing"


def test_a_new_project_gets_them_from_the_template(bundle, os_name):
    after, _ = bundle(None)
    assert _signature(after) == _signature(_template(os_name))


def test_a_users_higher_timeout_is_never_lowered(bundle, os_name):
    user = _old("v0.2.112", os_name)
    raised = {"pre-vercel-token-guard": 120, "pre-edit-context-inject": 90,
              "read-context-inject": 45}
    for stem, value in raised.items():
        for _e, _m, h in _regs(user, stem):
            h["timeout"] = value
    after, _ = bundle(user)
    for stem, value in raised.items():
        assert [h["timeout"] for _e, _m, h in _regs(after, stem)] == [value], stem


def test_a_value_that_never_shipped_is_the_users(bundle, os_name):
    user = _old("v0.2.112", os_name)
    _regs(user, "grep-context-inject")[0][2]["timeout"] = 7
    after, _ = bundle(user)
    assert [h["timeout"] for _e, _m, h in _regs(after, "grep-context-inject")] == [7]


# ── one registration per hook ───────────────────────────────────────────────
#
# Real shapes (three projects): the project once registered pre-tool-use by
# hand in a group with NO matcher — in two of them with the matcher on the
# hook itself, where Claude Code does not read it — and every update since
# has added the shipped `*` group beside it. A missing matcher and `*` are the
# same thing to Claude Code; it starts one process for two identical commands
# and applies the timeout of the LAST one, so the stale bound won or lost by
# file order (measured on 2.1.355).

HAND_MADE = {
    "timeout-2": {"type": "command", "timeout": 2},
    "timeout-3-shipped": {"type": "command", "timeout": 3},
    "matcher-on-the-hook": {"type": "command", "timeout": 5, "matcher": "Edit|Write"},
    "background": {"type": "command", "timeout": 5, "background": True},
}


def _with_hand_made(os_name: str, fields: dict, *, last: bool = False,
                    group: dict | None = None) -> dict:
    user = _old("v0.2.112", os_name)
    entry = {**(group or {}),
             "hooks": [{**fields, **_command(os_name, "pre-tool-use")}]}
    groups = user["hooks"]["PreToolUse"]
    groups.insert(len(groups) if last else 0, entry)
    return user


@pytest.mark.parametrize("last", [False, True], ids=["first", "last"])
@pytest.mark.parametrize("matcher", [{}, {"matcher": ""}, {"matcher": "*"}],
                         ids=["absent", "empty", "star"])
@pytest.mark.parametrize("shape", sorted(HAND_MADE))
def test_a_stale_second_registration_folds_into_the_shipped_one(
        bundle, os_name, shape, matcher, last):
    user = _with_hand_made(os_name, HAND_MADE[shape], last=last, group=matcher)
    assert len(_regs(user, "pre-tool-use")) == 2
    after, result = bundle(user)
    assert _regs(after, "pre-tool-use") == _regs(_template(os_name), "pre-tool-use")
    assert all(g.get("hooks") for g in after["hooks"]["PreToolUse"])
    assert not any("left" in w and "duplicate hook group" in w
                   for w in result.get("warnings", []))
    again, _ = bundle(after)
    assert again == after


def test_a_second_registration_with_a_higher_timeout_keeps_it(bundle, os_name):
    user = _with_hand_made(os_name, {"type": "command", "timeout": 60})
    after, _ = bundle(user)
    ((_e, matcher, hook),) = _regs(after, "pre-tool-use")
    assert (matcher, hook["timeout"]) == ("*", 60)


def test_a_registration_made_on_purpose_stays(bundle, os_name):
    """Another matcher, another command, or another setting is a decision."""
    invocation = _command(os_name, "pre-tool-use")
    user = _old("v0.2.112", os_name)
    own_matcher = {"matcher": "mcp__mine__.*", "hooks": [
        {"type": "command", "timeout": 5, **invocation}]}
    own_command = {"hooks": [
        {"type": "command", "timeout": 5, "command": "bash my-tools/check.sh"}]}
    own_setting = {"hooks": [{"type": "command", "timeout": 5, "async": True, **invocation}]}
    user["hooks"]["PreToolUse"] += copy.deepcopy([own_matcher, own_command, own_setting])
    after, _ = bundle(user)
    groups = after["hooks"]["PreToolUse"]
    assert own_matcher in groups and own_command in groups
    assert own_setting["hooks"][0] in [h for g in groups for h in g["hooks"]]
    assert ("*", 15) in [(m, h["timeout"]) for _e, m, h in _regs(after, "pre-tool-use")]


def test_a_matcherless_copy_of_a_narrow_hook_with_unread_keys_goes(bundle, os_name):
    """`background` and a `matcher` on the hook itself are keys Claude Code
    does not read: a copy that differs only in them is the shipped one."""
    user = _old("v0.2.112", os_name)
    user["hooks"]["PostToolUse"].insert(0, {"hooks": [
        {"type": "command", "timeout": 5, "matcher": "Edit|Write", "background": True,
         **_command(os_name, stem)} for stem in ("post-file-edit", "post-tool-security")]})
    after, _ = bundle(user)
    for stem in ("post-file-edit", "post-tool-security"):
        assert _regs(after, stem) == _regs(_template(os_name), stem)


def test_no_hook_is_registered_twice_after_any_whole_file_update(os_name):
    for tag in ("v0.1.6", "v0.2.79", "v0.2.100", "v0.2.109", "v0.2.112"):
        merged = smart_merge_settings(_old(tag, os_name), _template(os_name))
        count = collections.Counter(
            (e, m or "*", hook_command_text(h), h.get("if")) for e, m, h in _regs(merged))
        assert max(count.values()) == 1, (tag, count.most_common(3))
