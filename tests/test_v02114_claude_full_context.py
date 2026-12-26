# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.114: install/update set Claude Code's auto-compact window to the full 1M,
once, in the USER settings only (:mod:`vco_lib.claude_full_context`).

Every settings file here is under ``tmp_path``; the real one is never in scope.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import install
from tests.common.child_env import child_env
from vco_lib import claude_full_context as fc
from vco_lib import install_companions, jsonc_edit
from vco_lib import machine_migrations as mm
from vco_lib import vscode_settings as vs
from vco_lib.deferral_report import DeferralReport

REPO_ROOT = Path(__file__).resolve().parents[1]


def _file(tmp_path: Path, text: str | None) -> Path:
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir(exist_ok=True)
    if text is not None:
        path.write_text(text, encoding="utf-8")
    return path


def _run(tmp_path: Path, path: Path) -> dict:
    return fc.set_default(path=path, ledgers=[tmp_path / "a" / "l.json", tmp_path / "b" / "l.json"])


def _data(path: Path) -> dict:
    return jsonc_edit.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("text", [
    None, "", "{}\n", '{\n  "model": "opus"\n}\n', '{\n  // mine\n  "model": "opus", // why\n}\n',
    '{"modelSettings": {"claude-x": {"autoCompactWindow": 200000}}}\n',
])
def test_the_key_is_set_and_everything_else_stays(tmp_path, text) -> None:
    path = _file(tmp_path, text)
    before = _data(path) if text and text.strip() else {}
    assert _run(tmp_path, path)["ok"]
    assert _data(path) == {**before, "autoCompactWindow": 1000000}
    if text and "//" in text:
        assert "// mine" in path.read_text(encoding="utf-8") and "// why" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("value", [200000, "auto", None])
def test_a_value_already_there_is_kept(tmp_path, value) -> None:
    path = _file(tmp_path, json.dumps({"autoCompactWindow": value}))
    assert _run(tmp_path, path)["ok"]
    assert _data(path)["autoCompactWindow"] == value


def test_a_key_the_user_removes_or_changes_is_not_put_back(tmp_path) -> None:
    path = _file(tmp_path, "{}\n")
    _run(tmp_path, path)
    for text in ("{}\n", '{"autoCompactWindow": 300000}\n'):
        path.write_text(text, encoding="utf-8")
        assert _run(tmp_path, path)["targets"] == []
        assert path.read_text(encoding="utf-8") == text


def test_a_broken_file_is_untouched_and_tried_again(tmp_path) -> None:
    path = _file(tmp_path, "{broken")
    assert not _run(tmp_path, path)["ok"]
    assert path.read_text(encoding="utf-8") == "{broken"
    path.write_text("{}\n", encoding="utf-8")
    assert _run(tmp_path, path)["ok"] and _data(path)["autoCompactWindow"] == 1000000


def test_a_ledger_copy_that_cannot_be_written_does_not_lose_the_edit(tmp_path, monkeypatch) -> None:
    """The first copy said "added", the second failed, nothing was edited: retry."""
    path = _file(tmp_path, "{}\n")
    real = vs._write_owner_only_json

    def _second_fails(target, *a, **kw):
        if target.parent.name == "b":
            raise OSError("disk full")
        return real(target, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(vs, "_write_owner_only_json", _second_fails)
        assert not _run(tmp_path, path)["ok"]
    assert path.read_text(encoding="utf-8") == "{}\n"
    assert _run(tmp_path, path)["ok"] and _data(path)["autoCompactWindow"] == 1000000


def test_no_claude_folder_creates_nothing_and_is_tried_again(tmp_path) -> None:
    path = tmp_path / ".claude" / "settings.json"
    assert _run(tmp_path, path)["ok"] and not path.parent.exists()
    path.parent.mkdir()
    assert _run(tmp_path, path)["ok"] and _data(path)["autoCompactWindow"] == 1000000


def test_a_symlinked_settings_file_stays_a_link(tmp_path, monkeypatch) -> None:
    real = tmp_path / "dotfiles.json"
    real.write_text("{}\n", encoding="utf-8")
    link = tmp_path / "cfg" / "settings.json"
    link.parent.mkdir()
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("this account cannot create symlinks")
    monkeypatch.delenv("VCT_CLAUDE_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(link.parent))
    _run(tmp_path, fc.settings_path())
    assert link.is_symlink() and _data(real)["autoCompactWindow"] == 1000000


def test_projects_never_get_the_key() -> None:
    """A project value would outrank the user's own /autocompact."""
    for name in ("linux", "windows"):
        data = json.loads((REPO_ROOT / "templates" / f"settings.json.{name}.template").read_text(encoding="utf-8"))
        assert fc.SETTING not in data


@pytest.mark.parametrize("config_dir", [False, True])
def test_the_update_step_sets_it_once_and_says_so(tmp_path, monkeypatch, capsys, config_dir) -> None:
    """The real caller, ``install._run_machine_migrations``, through the child."""
    home, root = tmp_path / "home", tmp_path / "root"
    path = (tmp_path / "cfg" if config_dir else home / ".claude") / "settings.json"
    path.parent.mkdir(parents=True)
    home.mkdir(exist_ok=True)
    root.mkdir()
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for key, value in child_env(VCT_STATE_DIR=str(tmp_path / "vct"),
                                VCT_CLAUDE_DIR=str(path.parent)).items():
        monkeypatch.setenv(key, value)
    if config_dir:  # the harness's own variable, when nothing pins VCO's
        monkeypatch.delenv("VCT_CLAUDE_DIR")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(path.parent))
    monkeypatch.setattr(install_companions, "resolve_install_venv_python",
                        lambda _root, **_kw: Path(sys.executable))
    monkeypatch.setattr(install, "PROJECT_ROOT", root)
    monkeypatch.setattr(install, "_log_install_event", lambda *_a, **_kw: None)
    for leg in ("_metrics_archive", "_panel_default_pin", "_uri_handler"):
        monkeypatch.setattr(mm, leg, lambda *_a: {"ok": True, "targets": []})
    install._run_machine_migrations(DeferralReport())
    assert _data(path) == {"autoCompactWindow": 1000000}
    out = capsys.readouterr().out
    assert str(path) in out and "/autocompact" in out and "more tokens" in out
    trail = (root / ".claude/logs/auto-resolutions.jsonl").read_text(encoding="utf-8")
    assert mm.AUTO_RESOLUTION_FULL_CONTEXT in trail
    path.write_text("{}\n", encoding="utf-8")
    install._run_machine_migrations(DeferralReport())
    assert path.read_text(encoding="utf-8") == "{}\n"
