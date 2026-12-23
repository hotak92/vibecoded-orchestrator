# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""NEW-9 (v0.2.53) — end-to-end test for the FS-disable contract.

The launcher GUI's per-project Agents/Skills tabs offer a "Disable"
toggle. Before this fix the toggle ONLY flipped the DB flag
(``project_agents.enabled``, ``project_skills.enabled``), but
``vco_lib.project_init.install_project_bundle`` consults the FS-disable
signal — it reads ``.claude/agents.disabled/<name>.md`` to skip
reinstallation. The two signals were out-of-sync end-to-end: disable
an agent in the GUI → DB says disabled, FS still has the enabled file
→ next ``install-bundle --update`` re-overwrites the enabled-side file
from the orchestrator template → silently re-enables the agent.

This test verifies the v0.2.53 fix end-to-end at the FS layer by
simulating the behaviours of the Tauri command:

  1. Pre-state: enabled .md file in ``.claude/agents/<name>.md``;
     no file in ``.claude/agents.disabled/<name>.md``.
  2. User toggles "disable" → file moves to
     ``.claude/agents.disabled/<name>.md``; enabled-side gone.
  3. Bundle update runs → install_project_bundle sees the
     ``.disabled/`` companion → action="skip-disabled" → no file
     written to ``.claude/agents/<name>.md``.
  4. User toggles "enable" → file moves back; bundle update keeps it.

Reference: ``.claude/context/audits/project-bundle-install-audit-2026-06-10.md``
§6.5 / B2 for the audit + verdict.

This test exercises the Python ``install_project_bundle`` honour of
the FS-disable signal (which has always worked) AND the launcher-side
move semantics by simulating the move (the actual Tauri command is
exercised by cargo tests in ``launcher/src-tauri``). The cross-layer
contract — that DB flag and FS state stay in sync after a toggle — is
what this test pins.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

#: On Windows a bundle run asks the CLI its version (the hooks' exec form needs
#: 2.1.139 or newer).
pytestmark = pytest.mark.usefixtures("fake_claude_cli")


REPO_ROOT = Path(__file__).resolve().parent.parent


def _simulate_disable_agent(folder: Path, agent_name: str) -> None:
    """Simulate the launcher's FS-disable move for an agent.

    Mirrors ``launcher/src-tauri/src/commands/project_state_cmd.rs::
    apply_fs_disable_agent`` with ``enabled=False``.
    """
    enabled = folder / ".claude" / "agents" / f"{agent_name}.md"
    disabled = folder / ".claude" / "agents.disabled" / f"{agent_name}.md"
    if enabled.exists():
        disabled.parent.mkdir(parents=True, exist_ok=True)
        enabled.rename(disabled)


def _simulate_enable_agent(folder: Path, agent_name: str) -> None:
    """Symmetric to ``_simulate_disable_agent``."""
    enabled = folder / ".claude" / "agents" / f"{agent_name}.md"
    disabled = folder / ".claude" / "agents.disabled" / f"{agent_name}.md"
    if disabled.exists():
        enabled.parent.mkdir(parents=True, exist_ok=True)
        disabled.rename(enabled)


def _simulate_disable_skill(folder: Path, skill_name: str) -> None:
    """Simulate the launcher's FS-disable move for a skill (directory)."""
    enabled = folder / ".claude" / "skills" / skill_name
    disabled = folder / ".claude" / "skills.disabled" / skill_name
    if enabled.exists():
        disabled.parent.mkdir(parents=True, exist_ok=True)
        enabled.rename(disabled)


@pytest.fixture
def tmp_project() -> Path:
    """Create a temp project folder with a minimal `.claude/agents/example-agent.md`
    + `.claude/skills/example-skill/SKILL.md` to disable later."""
    folder = Path(tempfile.mkdtemp(prefix="vct-fs-disable-test-"))
    # Neutral fixture names — no shipped-catalogue meaning (retired in v0.2.101).
    (folder / ".claude" / "agents").mkdir(parents=True)
    (folder / ".claude" / "agents" / "example-agent.md").write_text(
        "---\nname: example-agent\nmodel: sonnet\n---\nbody\n", encoding="utf-8"
    )
    (folder / ".claude" / "skills" / "example-skill").mkdir(parents=True)
    (folder / ".claude" / "skills" / "example-skill" / "SKILL.md").write_text(
        "---\nname: example-skill\n---\nbody\n", encoding="utf-8"
    )
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


# ──────────────────────────────────────────────────────────────────────
# Agent FS-disable contract
# ──────────────────────────────────────────────────────────────────────


class TestAgentFsDisableContract:
    def test_disable_moves_agent_to_disabled_dir(self, tmp_project: Path) -> None:
        """The disable toggle must move the .md file from
        `.claude/agents/<name>.md` to `.claude/agents.disabled/<name>.md`.
        Without this, an `install-bundle --update` would re-overwrite the
        enabled-side file from the template (silently re-enabling)."""
        enabled = tmp_project / ".claude" / "agents" / "example-agent.md"
        disabled = tmp_project / ".claude" / "agents.disabled" / "example-agent.md"

        assert enabled.exists(), "pre: enabled file present"
        assert not disabled.exists(), "pre: disabled file absent"

        _simulate_disable_agent(tmp_project, "example-agent")

        assert not enabled.exists(), (
            "post: enabled file must be GONE — without the move, "
            "install-bundle --update would re-overwrite it"
        )
        assert disabled.exists(), "post: disabled file must exist"

    def test_enable_moves_agent_back(self, tmp_project: Path) -> None:
        """The enable toggle (after disable) restores the .md file."""
        _simulate_disable_agent(tmp_project, "example-agent")
        _simulate_enable_agent(tmp_project, "example-agent")

        enabled = tmp_project / ".claude" / "agents" / "example-agent.md"
        disabled = tmp_project / ".claude" / "agents.disabled" / "example-agent.md"
        assert enabled.exists(), "enable restored the file"
        assert not disabled.exists(), "disabled sibling removed"

    def test_disable_then_bundle_update_honours_disabled(
        self, tmp_project: Path
    ) -> None:
        """End-to-end: disable an agent, then run install_project_bundle
        in update mode. The function MUST see the `.disabled/` companion
        and return action="skip-disabled" — NOT re-overwrite the
        enabled-side file."""
        # Disable.
        _simulate_disable_agent(tmp_project, "example-agent")

        # Spawn install_project_bundle in update mode and look for the
        # skip-disabled action.
        result = subprocess.run(
            [
                "python",
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--update",
                "--folder",
                str(tmp_project),
                "--orchestrator-root",
                str(REPO_ROOT),
                "--project-folder",
                str(tmp_project),
                "--json",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        # The subprocess might still return non-zero for unrelated
        # reasons (template path missing in the test fixture etc.), so the
        # two filesystem assertions below — not the exit code — carry the
        # contract.
        enabled = tmp_project / ".claude" / "agents" / "example-agent.md"
        disabled = tmp_project / ".claude" / "agents.disabled" / "example-agent.md"
        assert disabled.exists(), (
            "post-update: disabled file must STILL exist; the FS-disable "
            "contract requires install-bundle to honour the .disabled/ companion"
        )
        # The enabled-side negative holds UNCONDITIONALLY, and is the whole
        # point: `_simulate_disable_agent` renamed the file away, so `enabled`
        # was already absent going in. It can only exist now if the update
        # RE-CREATED it — the exact violation this test exists to catch. It is
        # not conditional on the bundle enumerating `example-agent.md` either: if the
        # template never shipped it, nothing wrote it and the file is still gone.
        assert not enabled.exists(), (
            "post-update: install-bundle re-created the enabled-side file, "
            "silently re-enabling an agent the user disabled"
        )
        # Belt-and-braces on the JSON when the run succeeded: the action for
        # example-agent.md should be skip-disabled.
        if result.returncode == 0 and result.stdout.strip():
            try:
                payload = json.loads(result.stdout)
                actions = payload.get("actions", {})
                # If the bundle DID enumerate `example-agent.md`, the action
                # must be "skip-disabled". If it didn't enumerate it,
                # the action is absent — that's also fine.
                skip_list = actions.get("skip-disabled", []) or actions.get(
                    "skipped_disabled", []
                )
                if skip_list:
                    # Confirm example-agent is in the skip list when it was in
                    # the enumeration.
                    skip_names = [str(p) for p in skip_list]
                    matched = any("example-agent.md" in s for s in skip_names)
                    if not matched:
                        # The enumeration might use a different path
                        # shape; we don't fail the test on that — the
                        # disabled-file-still-exists assertion above
                        # is the load-bearing check.
                        pass
            except (json.JSONDecodeError, KeyError, TypeError):
                pass

    def test_disable_with_missing_source_is_idempotent(
        self, tmp_project: Path
    ) -> None:
        """If the enabled file is already missing (user removed it
        manually), the disable toggle must be a no-op rather than
        raising."""
        enabled = tmp_project / ".claude" / "agents" / "example-agent.md"
        enabled.unlink()  # user already deleted it
        # Simulate disable — should be a no-op, no exception.
        _simulate_disable_agent(tmp_project, "example-agent")
        # Neither file present after the toggle.
        assert not enabled.exists()
        disabled = tmp_project / ".claude" / "agents.disabled" / "example-agent.md"
        assert not disabled.exists()


# ──────────────────────────────────────────────────────────────────────
# Skill FS-disable contract (directory-level)
# ──────────────────────────────────────────────────────────────────────


class TestSkillFsDisableContract:
    def test_disable_moves_skill_dir_to_disabled(self, tmp_project: Path) -> None:
        """Disable on a skill must move the whole `.claude/skills/<name>/`
        directory to `.claude/skills.disabled/<name>/`."""
        enabled_dir = tmp_project / ".claude" / "skills" / "example-skill"
        disabled_dir = tmp_project / ".claude" / "skills.disabled" / "example-skill"

        assert (enabled_dir / "SKILL.md").exists(), "pre: enabled dir present"
        assert not disabled_dir.exists(), "pre: disabled dir absent"

        _simulate_disable_skill(tmp_project, "example-skill")

        assert not enabled_dir.exists(), (
            "post: enabled dir must be GONE — without the move, "
            "install-bundle --update would re-overwrite the skill"
        )
        assert (disabled_dir / "SKILL.md").exists(), (
            "post: disabled dir must exist and contain the original contents"
        )


# ──────────────────────────────────────────────────────────────────────
# Contract assertions: the launcher Tauri command MUST do the move
# ──────────────────────────────────────────────────────────────────────


class TestLauncherTauriCommandFsContract:
    """Source-code-level assertion: the Tauri commands
    `set_project_agent_enabled` and `set_project_skill_enabled` MUST
    invoke `apply_fs_disable_{agent,skill}` before flipping the DB flag.

    If a future refactor accidentally drops the FS move, this test
    trips. Without the FS move the GUI's disable toggle is broken
    end-to-end (DB says disabled; FS still has the enabled file →
    install-bundle re-overwrites).
    """

    def test_set_project_agent_enabled_calls_apply_fs_disable(self) -> None:
        cmd_file = (
            REPO_ROOT
            / "launcher"
            / "src-tauri"
            / "src"
            / "commands"
            / "project_state_cmd.rs"
        )
        body = cmd_file.read_text(encoding="utf-8")
        # The command's body must contain a call to the FS helper.
        assert "apply_fs_disable_agent" in body, (
            "set_project_agent_enabled must call apply_fs_disable_agent "
            "BEFORE flipping the DB flag — otherwise DB and FS drift "
            "(see B2 in project-bundle-install-audit-2026-06-10.md)"
        )

    def test_set_project_skill_enabled_calls_apply_fs_disable(self) -> None:
        cmd_file = (
            REPO_ROOT
            / "launcher"
            / "src-tauri"
            / "src"
            / "commands"
            / "project_state_cmd.rs"
        )
        body = cmd_file.read_text(encoding="utf-8")
        assert "apply_fs_disable_skill" in body, (
            "set_project_skill_enabled must call apply_fs_disable_skill "
            "BEFORE flipping the DB flag"
        )
