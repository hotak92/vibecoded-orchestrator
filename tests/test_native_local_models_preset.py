# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The native local model server's ``models.ini``.

``launch.json`` passes ``--models-preset <local-models>/models.ini`` to the
native ``llama-server``, but nothing wrote that file, so the native server
could not start. These tests pin the writer: install/update (through
``write_native_launch``) and the hub (``launch preset --json``, before every
start) both produce the preset, rendered with the HOST model paths.
"""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path

from vco_lib.local_model_server import launch
from vco_lib.local_model_server.preset import MODELS_MOUNT, native_model_path, render_preset


def _descriptor(tmp_path: Path) -> launch.LaunchDescriptor:
    return launch.native_launch_descriptor(
        tmp_path / "runtime" / "llama-server.exe",
        tmp_path / "local-models",
        port=11435,
        api_key_file=tmp_path / "keys" / "local-models.key",
        platform="win32",
    )


def test_write_native_launch_also_writes_the_preset_the_descriptor_names(tmp_path):
    models = tmp_path / "local-models"
    descriptor = _descriptor(tmp_path)

    launch.write_native_launch(descriptor, models)

    preset_arg = descriptor.argv[descriptor.argv.index("--models-preset") + 1]
    assert Path(preset_arg) == models / launch.NATIVE_PRESET_FILENAME
    assert Path(preset_arg).is_file(), "launch.json names a models.ini that was never written"


def test_the_native_preset_uses_host_paths_not_the_container_mount(tmp_path):
    models = tmp_path / "local-models"

    written = launch.write_native_preset(models)

    text = written.read_text(encoding="utf-8")
    assert text == render_preset(path_mapper=partial(native_model_path, models_dir=models))
    assert str(models) in text
    assert f"{MODELS_MOUNT}/" not in text


def test_rewriting_a_current_preset_keeps_the_same_bytes(tmp_path):
    models = tmp_path / "local-models"
    first = launch.write_native_preset(models).read_bytes()

    second = launch.write_native_preset(models).read_bytes()

    assert first == second


def test_the_preset_command_writes_beside_launch_json(tmp_path, monkeypatch, capsys):
    models = tmp_path / "local-models"
    monkeypatch.setattr(launch, "launch_path", lambda models_dir=None: models / launch.LAUNCH_FILENAME)

    assert launch.main(["preset", "--json"]) == 0

    reply = json.loads(capsys.readouterr().out)
    assert reply == {"ok": True, "preset": str(models / launch.NATIVE_PRESET_FILENAME)}
    assert (models / launch.NATIVE_PRESET_FILENAME).is_file()


def test_the_preset_command_reports_a_failed_write(tmp_path, monkeypatch, capsys):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("a file where the models directory should be", encoding="utf-8")
    monkeypatch.setattr(launch, "launch_path", lambda models_dir=None: blocker / launch.LAUNCH_FILENAME)

    assert launch.main(["preset", "--json"]) == 1

    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] is False and reply["error"]
