# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The shipped ``.env`` write protection is a rule Claude Code matches.

The settings templates' ``permissions.deny`` list used to protect a project's
``.env`` with ``Write(./.env)`` / ``Write(./.env.*)``. Current Claude Code
(2.1.353, and the same normaliser is in the 2.1.285 build) reports in
``/doctor``, for each of them::

    Permission deny rule (.claude/settings.json): Write(./.env) is not matched
    by file permission checks — only Edit(path) rules are. Use Edit(./.env)
    instead (Edit rules cover all file-editing tools).

so the rule was dead. Both templates now ship the ``Edit(...)`` spelling, and
the settings merge rewrites the superseded spelling an existing project
already carries — the bundle merge is user-wins on a list, so without that
step an updated project would keep the dead rule for good.

RED-PROOF: put ``"Write(./.env)"`` back in place of ``"Edit(./.env)"`` in
``templates/settings.json.linux.template`` → the template tests fail; drop
the supersede step from ``settings_merge.smart_merge_settings`` → the merge
tests fail.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import bundle_settings_io, settings_merge  # noqa: E402

TEMPLATES = (
    REPO_ROOT / "templates" / "settings.json.linux.template",
    REPO_ROOT / "templates" / "settings.json.windows.template",
)

#: The protection as shipped now, and the spelling it replaces.
EDIT_RULES = ("Edit(./.env)", "Edit(./.env.*)")
DEAD_RULES = ("Write(./.env)", "Write(./.env.*)")


def _template(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _deny(path: Path) -> list:
    return _template(path)["permissions"]["deny"]


@pytest.mark.parametrize("template", TEMPLATES, ids=[p.name for p in TEMPLATES])
def test_env_write_protection_is_an_edit_rule(template):
    """Both ``.env`` rules are ``Edit(path)`` rules, the only file-write form
    the permission check matches (``Read(...)`` stays: reads are matched)."""
    deny = _deny(template)
    assert all(rule in deny for rule in EDIT_RULES)
    assert deny[deny.index(EDIT_RULES[0]) + 1] == EDIT_RULES[1], \
        "the two .env rules stay adjacent, in the shipped order"


@pytest.mark.parametrize("template", TEMPLATES, ids=[p.name for p in TEMPLATES])
def test_no_dead_write_path_rule_is_shipped(template):
    """A ``Write(path)`` rule is never matched by file permission checks."""
    deny = _deny(template)
    assert not [rule for rule in deny if rule.startswith("Write(")], deny
    assert _deny(template).count("Read(./.env)") == 1


def test_superseded_rules_point_at_what_the_templates_ship_now():
    """The merge's rewrite table never names a rule the templates still ship
    (a key) or one they no longer ship (a value)."""
    table = settings_merge.SUPERSEDED_PERMISSION_RULES
    assert tuple(table) == DEAD_RULES
    assert tuple(table.values()) == EDIT_RULES
    for template in TEMPLATES:
        deny = _deny(template)
        assert not [rule for rule in deny if rule in table], template.name
        assert all(rule in deny for rule in table.values()), template.name


def test_merge_rewrites_the_rule_an_existing_project_carries():
    """A project updated from the old template gets the matched rule, in
    place; its own entries and the rest of the list are untouched."""
    existing = {"permissions": {"deny": [
        "Read(./.env)", "Read(./.env.*)", *DEAD_RULES, "Read(./secrets/**)",
        "Read(./private/**)"]}}
    template = {"permissions": {"deny": ["Read(./.env)", *EDIT_RULES,
                                         "Read(./secrets/**)", "Bash(mkfs*)"]}}
    out = settings_merge.smart_merge_settings(existing, template)
    assert out["permissions"]["deny"] == [
        "Read(./.env)", "Read(./.env.*)", *EDIT_RULES, "Read(./secrets/**)",
        "Read(./private/**)"]
    # user-wins on the list still holds for everything else
    assert "Bash(mkfs*)" not in out["permissions"]["deny"]
    assert existing["permissions"]["deny"][2] == DEAD_RULES[0]  # input intact


def test_merge_does_not_double_a_rule_the_project_already_holds():
    existing = {"permissions": {"deny": [*EDIT_RULES, *DEAD_RULES]}}
    out = settings_merge.smart_merge_settings(existing, {"permissions": {"deny": list(EDIT_RULES)}})
    assert out["permissions"]["deny"] == list(EDIT_RULES)


def test_merge_leaves_a_list_without_a_superseded_rule_alone():
    existing = {"permissions": {"allow": ["Bash(git *)"],
                                "deny": ["Read(./.env)", {"user": "entry"}]}}
    template = {"permissions": {"deny": ["Read(./.env)"]}}
    assert settings_merge.smart_merge_settings(existing, template) == existing


def test_merge_keeps_the_protection_a_user_removed_off():
    """A user who deleted the rule does not get it back: the list is theirs."""
    existing = {"permissions": {"deny": ["Read(./.env)"]}}
    template = {"permissions": {"deny": ["Read(./.env)", *EDIT_RULES]}}
    assert settings_merge.smart_merge_settings(existing, template) == existing


def test_merge_never_rewrites_a_users_allow_or_ask_list():
    """Only ``deny`` carries a VCO-shipped rule forward. The same spelling in
    a user's ``allow`` or ``ask`` list is their own decision and stays
    byte-for-byte: rewriting it would newly permit (or newly prompt for)
    exactly what it names."""
    template = {"permissions": {"deny": ["Read(./.env)", *EDIT_RULES]}}
    existing = {"permissions": {
        "allow": [*DEAD_RULES, "Bash(git *)"],
        "ask": [*DEAD_RULES],
        "deny": ["Read(./.env)", *DEAD_RULES]}}
    out = settings_merge.smart_merge_settings(existing, template)
    assert out["permissions"]["allow"] == [*DEAD_RULES, "Bash(git *)"]
    assert out["permissions"]["ask"] == list(DEAD_RULES)
    assert out["permissions"]["deny"] == ["Read(./.env)", *EDIT_RULES]
    # with nothing to carry forward in ``deny``, the file comes back unchanged
    untouched = {"permissions": {"allow": [*DEAD_RULES], "ask": [*DEAD_RULES],
                                 "deny": ["Read(./.env)"]}}
    assert settings_merge.smart_merge_settings(untouched, template) == untouched


@pytest.mark.parametrize("template", TEMPLATES, ids=[p.name for p in TEMPLATES])
def test_bundle_update_of_a_project_on_the_old_template(tmp_path, template):
    """The bundle's own entry point (``project_init`` -> ``merge_settings_template``):
    a project whose ``.claude/settings.json`` is the old template comes out
    ``merged`` with the matched rule — and a second run is a fixed point."""
    project = tmp_path / "project"
    target = project / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    old = _template(template)
    dead = [rule.replace("Edit(", "Write(", 1) if rule in EDIT_RULES else rule
            for rule in old["permissions"]["deny"]]
    old["permissions"]["deny"] = dead
    assert all(rule in dead for rule in DEAD_RULES)
    target.write_text(json.dumps(old, indent=2) + "\n", encoding="utf-8")

    def _write(path: Path, data: bytes):
        path.write_bytes(data)
        return None

    status, _ = bundle_settings_io.merge_settings_template(
        template, target, dry_run=False, write=_write, project_root=project)
    assert status == "merged"
    deny = json.loads(target.read_text(encoding="utf-8"))["permissions"]["deny"]
    assert all(rule in deny for rule in EDIT_RULES)
    assert not [rule for rule in deny if rule in DEAD_RULES]
    status_again, _ = bundle_settings_io.merge_settings_template(
        template, target, dry_run=False, write=_write, project_root=project)
    assert status_again == "unchanged"


# ── v0.2.113 (A-019): the Read rule for the secret file store ────────────

STORE_RULE = "Read(~/.vct-secrets/**)"


@pytest.mark.parametrize("template", TEMPLATES, ids=[p.name for p in TEMPLATES])
def test_the_file_store_is_denied_to_the_read_tool(template):
    assert _deny(template).count(STORE_RULE) == 1
    assert STORE_RULE in settings_merge.ADDED_DENY_RULES


def test_every_added_rule_is_shipped_by_every_template():
    for template in TEMPLATES:
        assert set(settings_merge.ADDED_DENY_RULES) <= set(_deny(template)), template.name


def _run_bundle_step(template: Path, project: Path) -> tuple[str, dict]:
    """The settings step plus the manifest write that follows it."""
    from vco_lib import settings_provenance
    from vco_lib.manifest_paths import manifest_path

    target = project / ".claude" / "settings.json"
    status, _ = bundle_settings_io.merge_settings_template(
        template, target, dry_run=False, project_root=project,
        write=lambda path, data: path.write_bytes(data) and None)
    manifest = manifest_path(project)
    prior = json.loads(manifest.read_text()) if manifest.is_file() else None
    payload: dict = {}
    settings_provenance.carry_record(payload, prior, project, status, None)
    manifest.write_text(json.dumps(payload))
    return status, json.loads(target.read_text(encoding="utf-8"))["permissions"]


@pytest.mark.parametrize("template", TEMPLATES, ids=[p.name for p in TEMPLATES])
def test_an_existing_project_gets_the_rule_once_and_keeps_its_own(tmp_path, template):
    project = tmp_path / "project"
    target = project / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    mine = {"allow": ["Bash(make *)"], "ask": ["Read(./x)"], "deny": ["Read(./private/**)"]}
    target.write_text(json.dumps({"permissions": mine}), encoding="utf-8")

    status, perms = _run_bundle_step(template, project)
    assert status == "merged"
    assert perms == {**mine, "deny": ["Read(./private/**)", STORE_RULE]}
    assert _run_bundle_step(template, project)[0] == "unchanged"

    # The user deletes it: the list is theirs, it does not come back.
    data = json.loads(target.read_text(encoding="utf-8"))
    data["permissions"]["deny"] = ["Read(./private/**)"]
    target.write_text(json.dumps(data), encoding="utf-8")
    assert _run_bundle_step(template, project) == ("unchanged", mine)


def test_a_rule_the_user_allows_is_not_denied_over_them():
    existing = {"permissions": {"allow": [STORE_RULE], "deny": []}}
    template = {"permissions": {"deny": [STORE_RULE]}}
    assert settings_merge.smart_merge_settings(existing, template) == existing
