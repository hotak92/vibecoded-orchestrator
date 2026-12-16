# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The hosted Windows/macOS smoke runs the SHIPPED native runtime path."""
from __future__ import annotations

from pathlib import Path

import yaml

from vco_lib.local_model_server import native


REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "native-local-models.yml"


def _document() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_native_smoke_targets_the_requested_runners_and_triggers() -> None:
    doc = _document()
    assert doc["jobs"]["native"]["strategy"]["fail-fast"] is False
    rows = doc["jobs"]["native"]["strategy"]["matrix"]["include"]
    assert {(row["os"], row["host_os"], row["arch"], row["backend"]) for row in rows} == {
        ("windows-latest", "windows", "x64", "cpu"),
        ("macos-14", "macos", "arm64", "metal"),
    }
    assert doc["jobs"]["native"]["runs-on"] == "${{ matrix.os }}"
    assert "continue-on-error" not in WORKFLOW.read_text(encoding="utf-8")
    triggers = doc.get("on", doc.get(True))
    assert triggers is not None
    assert triggers["pull_request"]["branches"] == ["main"]
    assert triggers["push"]["branches"] == ["release/**"]
    assert triggers["workflow_dispatch"] == {}


def test_native_smoke_provisions_the_pinned_asset_through_the_install_entry_point() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    # install_step() has no module CLI: its real provisioning call is
    # native.provision(). The workflow must not carry a second downloader.
    assert "native.load_pins()" in text
    assert "native.provision(" in text
    assert "expected_assets = pins.for_backend(" in text
    assert "result.asset == expected_assets[0].name" in text
    assert "safe_extract(" not in text, "native.provision owns verification and safe extraction"
    pins = native.load_pins()
    for host_os, arch, backend in (("windows", "x64", "cpu"), ("macos", "arm64", "metal")):
        assets = pins.for_backend(host_os, arch, backend)
        assert len(assets) == 1 and assets[0].role == "server"
        assert assets[0].name in native.PIN_TABLE.read_text(encoding="utf-8")
        assert assets[0].url.startswith(pins.url_prefix)
    assert 'subprocess.run([str(exe), "--list-devices"]' in text
    assert 'parse_device_list' in text


def test_native_smoke_uses_the_descriptor_key_gate_and_shipped_stop() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "api_key.ensure_key(root)" in text
    assert 'launch_path = models_dir / launch.LAUNCH_FILENAME' in text
    assert '"--api-key-file" in descriptor["argv"]' in text
    assert 'status("/health") == 200' in text
    assert 'f"{base}/v1/models"' in text
    assert "caught.value.code == 401" in text
    assert "response.status == 200" in text
    assert "api_key.auth_headers(root)" in text
    assert "stop_native_servers(" in text
    assert "port_is_free(port)" in text
    assert "print(key" not in text and "print(headers" not in text
