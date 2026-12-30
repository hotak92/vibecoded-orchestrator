# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.104 harness K1/K3: worktree-lane KG writes and the commit hand-off line.

K1: ``store_knowledge_node`` resolves a relative ``file_path`` against
``KG_BASE_DIR`` (the MAIN checkout); the response says so (``path_note``). An
absolute ``file_path`` inside a linked worktree of that checkout is stored
relative to the worktree. K3: every shipped implementer lane that forbids git
tells the coordinator-commits hand-off.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "claude_mcp_servers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.test_v0273_kg_write_path import (  # noqa: E402
    _FakeCollection,
    _patch_server_for_store,
    _server,
    _store,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


@pytest.fixture
def repo_and_worktree(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    (main / "a.txt").write_text("x")
    _git(main, "add", "a.txt")
    _git(main, "commit", "-q", "-m", "init")
    wt = tmp_path / "lane"
    _git(main, "worktree", "add", "-q", "-b", "lane", str(wt))
    return main, wt


def test_relative_path_reports_main_checkout(monkeypatch, tmp_path):
    coll = _FakeCollection()
    _patch_server_for_store(monkeypatch, tmp_path, coll)
    res = _store(_server())
    assert res["absolute_path"] == str(tmp_path / "knowledge/concepts/sample_a.md")
    assert "KG_BASE_DIR" in res["path_note"]
    assert "absolute path" in res["path_note"]
    assert str(tmp_path) in res["path_note"]


def test_absolute_path_in_linked_worktree_is_relative_to_it(
        monkeypatch, repo_and_worktree):
    main, wt = repo_and_worktree
    coll = _FakeCollection()
    _patch_server_for_store(monkeypatch, main, coll)
    target = wt / "knowledge" / "concepts" / "lane_node.md"
    res = _store(_server(), file_path=str(target))
    assert target.exists()
    assert not (main / "knowledge").exists(), "must not land in the main checkout"
    assert res["file_path"] == "knowledge/concepts/lane_node.md"
    assert str(wt) in res["path_note"]


def test_absolute_path_outside_any_worktree_is_stored_as_is(
        monkeypatch, repo_and_worktree, tmp_path):
    main, _wt = repo_and_worktree
    coll = _FakeCollection()
    _patch_server_for_store(monkeypatch, main, coll)
    other = tmp_path / "elsewhere" / "n.md"
    res = _store(_server(), file_path=str(other))
    assert Path(res["file_path"]) == other
    assert "path_note" not in res


def test_linked_worktree_root_is_none_for_a_foreign_repo(tmp_path, repo_and_worktree):
    main, _wt = repo_and_worktree
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    _git(foreign, "init", "-q")
    (foreign / "b.txt").write_text("x")
    _git(foreign, "add", "b.txt")
    _git(foreign, "commit", "-q", "-m", "i")
    fwt = tmp_path / "foreign-lane"
    _git(foreign, "worktree", "add", "-q", "-b", "fl", str(fwt))
    srv = _server()
    assert srv._linked_worktree_root(fwt / "k" / "n.md", main) is None


def test_tool_docstring_names_the_worktree_rule():
    doc = _server().store_knowledge_node.__doc__ or getattr(
        getattr(_server().store_knowledge_node, "fn", None), "__doc__", "") or ""
    assert "WORKTREE LANES" in doc and "ABSOLUTE" in doc


GATEWAY_AGENTS = REPO_ROOT / "templates" / "agents" / "module-gateway"

#: Every shipped implementer lane. Owner ruling 2026-11-03: they run isolated,
#: so they commit their own work on the worktree's current HEAD (detached for
#: a harness worktree; the coordinator names the branch at merge).
IMPLEMENTER_LANES = (
    "deepseek-implementer",
    "glm-implementer",
    "kimi-implementer",
    "qwen-flash-sweeper",
    "qwen-implementer",
)
COMMIT_ALLOWANCE = "`git add` and `git commit` on your worktree's current HEAD only"
COMMIT_DETACHED = ("otherwise the detached HEAD the harness created. Never create or "
                   "switch a branch: the coordinator names the branch when it merges.")
COMMIT_BOUNDARY = "Never push, stash, checkout, switch, restore, reset or clean"
READ_ONLY_GIT = "Read-only `git status`, `git diff` and `git log` are fine"


def _squash(text: str) -> str:
    """Collapse the definitions' hard wrapping so a phrase can be asserted."""
    return " ".join(text.split())


def test_every_implementer_lane_commits_on_its_own_branch():
    """An isolated implementer lane MAY commit; the old blanket ban is gone.

    Both halves are pinned because either alone is a defect: a lane told only
    "you may commit" may push or reset, and a lane told only "not push"
    cannot hand its work over.
    """
    assert len(IMPLEMENTER_LANES) >= 5
    for name in IMPLEMENTER_LANES:
        text = (GATEWAY_AGENTS / f"{name}.md").read_text(encoding="utf-8")
        squashed = _squash(text)
        assert "NEVER run any git command" not in text, name
        assert "The coordinator commits" not in text, name
        assert _squash(COMMIT_ALLOWANCE) in squashed, name
        assert _squash(COMMIT_DETACHED) in squashed, name
        assert "Co-Authored-By" in squashed, name
        assert _squash(COMMIT_BOUNDARY) in squashed, name
        assert _squash(READ_ONLY_GIT) in squashed, name
        assert "own worktree branch" not in squashed, name


def test_the_kimi_trailer_names_only_the_model_that_answered():
    """Q4 (v0.2.106): Kimi lane commits carried a stray ``Co-Authored-By:
    Claude Code …`` line beside the Kimi one — the definition says the
    trailer names only the model that answered."""
    squashed = _squash((GATEWAY_AGENTS / "kimi-implementer.md").read_text(encoding="utf-8"))
    assert "The trailer names only the model that answered" in squashed
    assert "`Co-Authored-By: Kimi K3.1 Pro`" in squashed
    assert "no second line such as `Co-Authored-By: Claude Code …`" in squashed


def test_read_only_gateway_lanes_never_run_a_mutating_git_command():
    """The allowance is for lanes that write source, not for report-only ones:
    those may read history (log/diff/show) but never run a git command that
    mutates."""
    for name in (
        "deepseek-researcher",
        "glm-flash-researcher",
        "glm-planner",
        "glm-reviewer",
        "kimi-reviewer",
        "kimi-flash-researcher",
    ):
        squashed = _squash(
            (GATEWAY_AGENTS / f"{name}.md").read_text(encoding="utf-8"))
        assert ("never run git commands that mutate" in squashed
                or "never run a git command that mutates" in squashed), name


def test_commit_rule_is_stated_in_the_claude_templates_and_the_guide():
    for rel in (
        "templates/CLAUDE.md.template",
        "templates/ORCHESTRATOR-CLAUDE.md.template",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert ("commit its own work on its worktree's current HEAD (the "
                "detached HEAD the harness created") in text, rel
        assert "Co-Authored-By" in text, rel

    guide = (
        REPO_ROOT / "templates" / "agents" / "WORKTREE_ISOLATION_GUIDE.md"
    ).read_text(encoding="utf-8")
    assert "## Committing inside the worktree" in guide
    assert "`git add` and `git commit`" in guide
    assert "**detached HEAD**" in guide
    assert ("never run a git command that mutates (read-only `git log` /"
            in guide)
    assert "still never run git:" not in guide
    assert "never `push`" in guide


# ---------------------------------------------------------------------------
# Review round fixes (B-M1 matcher migration, B-M2/L2 path containment, L4 note)
# ---------------------------------------------------------------------------

OLD_MATCHER = "ScheduleWakeup|CronCreate|Monitor"
NEW_MATCHER = "ScheduleWakeup|CronCreate"


def _wait_guard_matchers(doc: dict) -> list:
    from vco_lib.hooks_settings import hook_command_text

    return [g.get("matcher") for g in doc["hooks"]["PreToolUse"]
            if any("wait-guard" in hook_command_text(h) for h in g["hooks"])]


#: The settings templates as shipped at 5b896ee0 (before the Monitor matcher
#: left the self-wake group) — byte-for-byte what an installed project carries.
_OLD_TEMPLATES = REPO_ROOT / "tests" / "fixtures" / "settings_templates_5b896ee0"


def _templates(flavour: str) -> tuple:
    import json

    name = f"settings.json.{flavour}.template"
    return (json.loads((_OLD_TEMPLATES / name).read_text(encoding="utf-8")),
            json.loads((REPO_ROOT / "templates" / name).read_text(encoding="utf-8")))


@pytest.mark.parametrize("flavour", ["linux", "windows"])
def test_installed_old_self_wake_group_is_migrated_not_duplicated(flavour):
    import copy

    from vco_lib import settings_merge

    installed, template = _templates(flavour)
    assert OLD_MATCHER in _wait_guard_matchers(installed)

    merged = settings_merge.smart_merge_settings(installed, template)
    got = _wait_guard_matchers(merged)
    assert OLD_MATCHER not in got
    assert got.count(NEW_MATCHER) == 1
    assert sorted(got, key=str) == sorted(_wait_guard_matchers(template), key=str)
    # fixed point
    assert settings_merge.smart_merge_settings(copy.deepcopy(merged), template) == merged


@pytest.mark.parametrize("flavour", ["linux", "windows"])
def test_user_group_with_own_hook_keeps_its_matcher_and_is_not_doubled(flavour):
    """A self-wake group that also holds the user's own hook is theirs: it
    keeps the old matcher (W5-D contract) — and the template's new-matcher
    group must not register wait-guard a second time (review R18 LOW-1)."""
    import copy

    from vco_lib import settings_merge

    installed, template = _templates(flavour)
    for g in installed["hooks"]["PreToolUse"]:
        if g.get("matcher") == OLD_MATCHER:
            g["hooks"].append({"type": "command", "command": "bash ~/mine.sh"})
    merged = settings_merge.smart_merge_settings(installed, template)
    got = _wait_guard_matchers(merged)
    assert OLD_MATCHER in got, "the user's group keeps its matcher"
    assert NEW_MATCHER not in got, "wait-guard registered twice on ScheduleWakeup/CronCreate"
    mine = [g for g in merged["hooks"]["PreToolUse"] if g.get("matcher") == OLD_MATCHER]
    assert any(h.get("command") == "bash ~/mine.sh" for h in mine[0]["hooks"])
    assert settings_merge.smart_merge_settings(copy.deepcopy(merged), template) == merged


def test_spoofed_git_file_with_nonexistent_gitdir_is_rejected(repo_and_worktree, tmp_path):
    main, _wt = repo_and_worktree
    evil = tmp_path / "evil"
    evil.mkdir()
    (evil / ".git").write_text(f"gitdir: {main}/.git/worktrees/does-not-exist\n")
    assert _server()._linked_worktree_root(evil / "k" / "n.md", main) is None


def test_gitdir_without_reciprocal_pointer_is_rejected(repo_and_worktree, tmp_path):
    main, _wt = repo_and_worktree
    real = next((main / ".git" / "worktrees").iterdir())
    evil = tmp_path / "evil2"
    evil.mkdir()
    (evil / ".git").write_text(f"gitdir: {real}\n")  # exists, but points back at lane
    assert _server()._linked_worktree_root(evil / "k" / "n.md", main) is None


def test_pruned_worktree_stale_marker_is_rejected(repo_and_worktree):
    import shutil

    main, wt = repo_and_worktree
    gitdir = next((main / ".git" / "worktrees").iterdir())
    moved = main.parent / "pruned-gitdir"
    shutil.move(str(gitdir), str(moved))  # what `git worktree prune` leaves
    assert _server()._linked_worktree_root(wt / "k" / "n.md", main) is None


def test_dotdot_cannot_escape_the_worktree_while_claiming_it(
        monkeypatch, repo_and_worktree):
    main, wt = repo_and_worktree
    _patch_server_for_store(monkeypatch, main, _FakeCollection())
    sneaky = f"{wt}/knowledge/../../main/knowledge/x.md"
    res = _store(_server(), file_path=sneaky)
    assert ".." not in res["absolute_path"]
    assert res["absolute_path"] == str(main / "knowledge" / "x.md")
    assert res["file_path"] == "knowledge/x.md"
    assert "worktree" not in res.get("path_note", "")


def test_relative_path_note_is_short(monkeypatch, tmp_path):
    _patch_server_for_store(monkeypatch, tmp_path, _FakeCollection())
    res = _store(_server())
    assert len(res["path_note"].replace(str(tmp_path), "<base>")) < 100


def test_symlinked_git_marker_does_not_claim_a_worktree(repo_and_worktree, tmp_path):
    """R18 LOW-2: ``evil/.git`` symlinked to a real worktree's marker passes
    the reciprocal check only if the marker is resolved — it must not."""
    main, wt = repo_and_worktree
    evil = tmp_path / "evil3"
    evil.mkdir()
    (evil / ".git").symlink_to(wt / ".git")
    assert _server()._linked_worktree_root(evil / "knowledge" / "x.md", main) is None


def test_symlinked_worktree_directory_still_resolves(repo_and_worktree, tmp_path):
    main, wt = repo_and_worktree
    lnk = tmp_path / "lnk"
    lnk.symlink_to(wt, target_is_directory=True)
    assert _server()._linked_worktree_root(lnk / "knowledge" / "x.md", main) == lnk


def test_relative_dotdot_escaping_the_base_is_refused(monkeypatch, tmp_path):
    """R18 NIT-3: the relative arm folds ``..`` too, and a path that climbs
    out of KG_BASE_DIR is refused, never written outside it."""
    base = tmp_path / "proj"
    base.mkdir()
    _patch_server_for_store(monkeypatch, base, _FakeCollection())
    res = _store(_server(), file_path="knowledge/concepts/../../../x.md")
    assert res.get("success") is False and res["file_written"] is False
    assert not (tmp_path / "x.md").exists()


def test_relative_dotdot_inside_the_base_is_folded(monkeypatch, tmp_path):
    _patch_server_for_store(monkeypatch, tmp_path, _FakeCollection())
    res = _store(_server(), file_path="knowledge/concepts/sub/../sample_b.md")
    assert ".." not in res["file_path"] and ".." not in res["absolute_path"]
    assert res["absolute_path"] == str(tmp_path / "knowledge" / "concepts" / "sample_b.md")
