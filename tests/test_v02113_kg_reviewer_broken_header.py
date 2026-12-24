# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A node whose YAML header was broken BEFORE the review.

Field 2026-12-23: 33 of 33 "made the node's YAML frontmatter unparseable"
reverts were edits of nodes whose own header never parsed (``tags: [#a, #b]``,
an unquoted ``title: a: b``); the reviewer had changed only ``updated:``, as it
may, and its whole body text was thrown away. Such a header is now compared as
text — and a lock written in it is honoured, which it was not before.
"""
from __future__ import annotations

import subprocess

import pytest

from vco_lib import kg_reviewer_guard as g

HASH_TAGS = ("title: Wrapper\ntype: concept\ntags: [#mid-level, #python]\n"
             "created: 2026-04-09T10:00:00Z\nupdated: 2026-12-11T00:00:00Z\n"
             "status: active")
COLON_TITLE = ("title: hub: the central service\ntype: tool\ntags: [hub, v0.2.21]\n"
               "updated: 2026-10-23T15:00:00Z\nstatus: active")
BODY = "\n# Node\n\nAn original line.\n"
ADDED = BODY + "\n## Status after abc1234\n\nA new fact.\n"


def _node(header: str, body: str = BODY) -> str:
    return f"---\n{header}\n---\n{body}"


def _bump(header: str, value: str = "2026-12-22T00:00:00Z") -> str:
    return "\n".join(f"updated: {value}" if ln.startswith("updated:") else ln
                     for ln in header.splitlines())


@pytest.mark.parametrize("header", [HASH_TAGS, COLON_TITLE])
def test_an_append_to_a_node_with_a_broken_header_is_kept(header):
    assert g._parse_fm(header) is None, "the fixture must be broken"
    assert g.edit_violation(_node(header), _node(header, ADDED)) is None
    assert g.edit_violation(_node(header), _node(_bump(header), ADDED)) is None


def test_the_updated_line_may_be_added():
    header = HASH_TAGS.replace("updated: 2026-12-11T00:00:00Z\n", "")
    post = header + "\nupdated: 2026-12-22T00:00:00Z"
    assert g.edit_violation(_node(header), _node(post, ADDED)) is None


@pytest.mark.parametrize("change", [
    lambda h: h.replace("status: active", "status: final"),
    lambda h: h.replace("tags: [#mid-level, #python]", "tags: [mid-level, python]"),
    lambda h: h.replace("title: Wrapper\n", ""),
    lambda h: h + "\nconfidence: high",
    lambda h: h + "\nupdated: 2026-12-23T00:00:00Z",
    lambda h: _bump(h, "[a"),
    lambda h: _bump(h, "{a: 1}"),
    lambda h: _bump(h, "a: b"),
], ids=["status", "tags-repaired", "title-removed", "key-added", "updated-twice",
        "updated-open-list", "updated-mapping", "updated-colon"])
def test_every_other_header_change_is_reverted(change):
    reason = g.edit_violation(_node(HASH_TAGS), _node(change(HASH_TAGS), ADDED))
    assert reason and "already unparseable" in reason


def test_the_body_rule_still_applies():
    reason = g.edit_violation(_node(HASH_TAGS), _node(HASH_TAGS, "\n# Node\n"))
    assert reason and "original line" in reason


def test_breaking_a_header_that_parsed_is_still_reverted():
    good = "title: Wrapper\ntags: [python]\nupdated: 2026-12-11T00:00:00Z"
    bad = good.replace("[python]", "[#python]")
    assert g.edit_violation(_node(good), _node(bad, ADDED)) == (
        "made the node's YAML frontmatter unparseable")
    assert g.edit_violation(_node(good), _node(_bump(good, "a: b"), ADDED)) == (
        "made the node's YAML frontmatter unparseable")


@pytest.mark.parametrize("header, why", [
    ("title: a: b\ntags: [#decision, #python]\nstatus: active", "decision"),
    ("title: a: b\ntags:\n  - python\n  - \"#adr\"\nstatus: active", "adr"),
    ("title: a: b\ntype: Decision  # why\nstatus: active", "decision"),
    ("title: a: b\nstatus: 'archived'", "archived"),
    ("title: a: b\nmetadata:\n  status: final", "final"),
])
def test_a_lock_in_a_broken_header_holds(header, why):
    assert g._parse_fm(header) is None
    assert why in (g.text_lock_reason(_node(header)) or "")
    reason = g.edit_violation(_node(header), _node(header, ADDED))
    assert reason and "locked node" in reason


def test_a_broken_header_without_a_lock_is_not_locked():
    assert g.text_lock_reason(_node(HASH_TAGS)) is None
    assert g.text_lock_reason(_node(COLON_TITLE)) is None


def test_the_prompt_says_how_a_new_header_stays_parseable(tmp_path):
    from vco_lib import kg_reviewer_prompt as p

    for args in (["init", "-q"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                  "commit", "-q", "--allow-empty", "-m", "s"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    text = p.build_prompt(p.collect_commit(tmp_path), tmp_path)
    assert "in double\n   quotes" in text and 'tags without "#"' in text
