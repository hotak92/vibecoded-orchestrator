"""v0.2.113: install/update let VS Code open Claude Code links without a
question, once per settings file (:mod:`vco_lib.vscode_uri_handler`).

Every settings file here is under ``tmp_path``; the real one is never in scope.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import install
from tests.common.child_env import child_env
from vco_lib import install_companions, jsonc_edit
from vco_lib import machine_migrations as mm
from vco_lib import vscode_settings as vs
from vco_lib import vscode_uri_handler as uh
from vco_lib.deferral_report import DeferralReport


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    return tmp_path / "state" / "ledger.json"


def _settings(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "Code" / "User" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _ids(path: Path) -> list:
    return jsonc_edit.loads(path.read_text(encoding="utf-8"))[uh.SETTING]


def _run(ledger: Path, *paths: Path) -> dict:
    return uh.confirm_everywhere(ledgers=[ledger, _copy(ledger)], targets=[str(p) for p in paths])


def _copy(ledger: Path) -> Path:
    return ledger.parent.parent / "root" / "copy.json"


@pytest.mark.parametrize("text, kept", [
    ('{\n    "editor.fontSize": 13\n}\n', ['"editor.fontSize": 13']),
    ('{\n  // mine\n  "a": 1, // why\n}\n', ["// mine", "// why"]),
    ('{\n  "%s": ["x.y"],\n  "b": 2 // keep\n}\n' % uh.SETTING, ['"x.y"', "// keep"]),
    ('{\n  "%s": [\n    "x.y", // the mail one\n    "z.w" // last\n  ]\n}\n' % uh.SETTING,
     ['"x.y", // the mail one', "// last"]),
    ('{\n  "%s": [\n    "x.y", // trailing comma\n  ],\n}\n' % uh.SETTING,
     ['"x.y",', "// trailing comma"]),
    ('{\n  "%s": [ /* none yet */ ],\n}\n' % uh.SETTING, ["/* none yet */"]),
])
def test_the_id_is_added_and_everything_else_stays(tmp_path, ledger, text, kept) -> None:
    path = _settings(tmp_path, text)
    before = jsonc_edit.loads(text)
    result = _run(ledger, path)
    assert result["ok"], result
    assert _ids(path) == [*before.get(uh.SETTING, []), uh.EXTENSION_ID]
    after = jsonc_edit.loads(path.read_text(encoding="utf-8"))
    assert {k: v for k, v in after.items() if k != uh.SETTING} == {
        k: v for k, v in before.items() if k != uh.SETTING}
    for piece in kept:
        assert piece in path.read_text(encoding="utf-8")
    assert Path(result["targets"][0]["backup_path"]).read_text(encoding="utf-8") == text


def test_an_entry_the_user_removes_stays_removed(tmp_path, ledger) -> None:
    path = _settings(tmp_path, "{}\n")
    _run(ledger, path)
    path.write_text('{"%s": []}\n' % uh.SETTING, encoding="utf-8")
    assert _run(ledger, path)["targets"] == []
    assert _ids(path) == []


@pytest.mark.parametrize("lost", ["ledger", "copy"])
def test_a_lost_ledger_does_not_bring_it_back(tmp_path, ledger, lost) -> None:
    path = _settings(tmp_path, "{}\n")
    _run(ledger, path)
    path.write_text("{}\n", encoding="utf-8")
    gone = ledger if lost == "ledger" else _copy(ledger)
    gone.unlink()
    assert _run(ledger, path) == {"ok": True, "targets": [], "message": ""}
    assert path.read_text(encoding="utf-8") == "{}\n"
    assert gone.is_file(), "the lost one is written again"


def test_an_entry_already_there_is_left_and_not_put_back_later(tmp_path, ledger) -> None:
    text = '{"%s": ["Anthropic.claude-code"]}\n' % uh.SETTING
    path = _settings(tmp_path, text)
    assert _run(ledger, path)["targets"][0]["status"] == uh.PRESENT
    assert path.read_text(encoding="utf-8") == text
    path.write_text("{}\n", encoding="utf-8")
    _run(ledger, path)
    assert path.read_text(encoding="utf-8") == "{}\n"


def test_a_file_it_cannot_edit_is_untouched_and_tried_again(tmp_path, ledger) -> None:
    text = '{"%s": "x.y"}\n' % uh.SETTING
    path = _settings(tmp_path, text)
    result = _run(ledger, path)
    assert not result["ok"] and path.read_text(encoding="utf-8") == text
    path.write_text("{}\n", encoding="utf-8")
    assert _run(ledger, path)["ok"] and _ids(path) == [uh.EXTENSION_ID]


def test_an_unreadable_ledger_edits_nothing(tmp_path, ledger) -> None:
    path = _settings(tmp_path, "{}\n")
    ledger.parent.mkdir()
    ledger.write_text("{broken", encoding="utf-8")
    assert not _run(ledger, path)["ok"]
    assert path.read_text(encoding="utf-8") == "{}\n"


@pytest.mark.parametrize("platform, rel", [
    ("linux", ".config/Code/User/settings.json"),
    ("darwin", "Library/Application Support/Code/User/settings.json"),
    ("win32", "AppData/Roaming/Code/User/settings.json"),
])
def test_it_finds_the_user_settings_on_every_os(tmp_path, ledger, monkeypatch, platform, rel) -> None:
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    real = vs.detect_targets
    monkeypatch.setattr(vs, "detect_targets",
                        lambda: real(platform_key=platform, home=tmp_path, env={}))
    assert uh.confirm_everywhere(ledgers=[ledger])["ok"]
    assert _ids(path) == [uh.EXTENSION_ID]


def test_the_update_step_adds_it_once_and_says_so(tmp_path, monkeypatch, capsys) -> None:
    """The real caller, ``install._run_machine_migrations``, through the child."""
    path = _settings(tmp_path, "{}\n")
    home, root = tmp_path / "home", tmp_path / "root"
    home.mkdir()
    root.mkdir()
    for key, value in child_env(
        VCT_STATE_DIR=str(tmp_path / "vct"), VCT_VSCODE_SETTINGS_FILES=str(path),
        VCT_USER_HOME_OVERRIDE=str(home), XDG_CONFIG_HOME=str(home / ".config"),
        APPDATA=str(home / "AppData" / "Roaming"),
    ).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(install_companions, "resolve_install_venv_python",
                        lambda _root, **_kw: Path(sys.executable))
    monkeypatch.setattr(install, "PROJECT_ROOT", root)
    monkeypatch.setattr(install, "_log_install_event", lambda *_a, **_kw: None)
    monkeypatch.setattr(mm, "_metrics_archive", lambda _event: {"ok": True})
    monkeypatch.setattr(mm, "_full_context", lambda *_a: {"ok": True, "targets": []})
    install._run_machine_migrations(DeferralReport())
    assert _ids(path) == [uh.EXTENSION_ID]
    out = capsys.readouterr().out
    assert uh.SETTING in out and str(path) in out and "Remove the entry" in out
    trail = (root / ".claude/logs/auto-resolutions.jsonl").read_text(encoding="utf-8")
    assert mm.AUTO_RESOLUTION_URI_HANDLER in trail
    path.write_text(json.dumps({}), encoding="utf-8")
    (tmp_path / "vct" / vs.STASH_SUBDIR / uh.LEDGER_BASENAME).unlink()  # <vct_root> wiped
    install._run_machine_migrations(DeferralReport())
    assert path.read_text(encoding="utf-8") == "{}"
