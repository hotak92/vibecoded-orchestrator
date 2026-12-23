# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Pin the launcher's WebView2 cache-limiting settings in tauri.conf.json.

A Windows user reported the Windows launcher (WebView2) accumulating ~184 GB of
cumulative disk writes. The root cause is the unbounded default WebView2
user-data folder plus Chromium's default (uncapped) disk/shader caches.
The fix is configuration-only, in ``launcher/src-tauri/tauri.conf.json``:

* ``dataDirectory`` pins the user-data folder under the app data dir so it
  is findable/cleanable (field valid for the pinned tauri-utils 2.9.2:
  ``WindowConfig::data_directory``, serde ``dataDirectory`` /
  ``data-directory``, ``deny_unknown_fields``).
* ``additionalBrowserArgs`` caps the HTTP disk cache and disables the GPU
  shader disk cache. Because a custom arg string FULLY REPLACES wry 0.55.0's
  defaults (``wry-0.55.0/src/webview2/mod.rs:293-295``), wry's default
  ``--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection`` must be
  repeated explicitly or it is silently lost.

This test pins each required piece so a future edit cannot drop one.
"""
from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TAURI_CONF = REPO_ROOT / "launcher" / "src-tauri" / "tauri.conf.json"

_REQUIRED_DISABLE_FEATURES = (
    "msWebOOUI,msPdfOOUI,msSmartScreenProtection"
)
_DISK_CACHE_SIZE = "--disk-cache-size=134217728"
_DISABLE_GPU_SHADER_CACHE = "--disable-gpu-shader-disk-cache"


def _load_window() -> dict:
    conf = json.loads(TAURI_CONF.read_text(encoding="utf-8"))
    windows = conf["app"]["windows"]
    assert isinstance(windows, list) and windows, "app.windows must be non-empty"
    return windows[0]


def test_tauri_conf_is_valid_json_with_a_window() -> None:
    # A parse failure here fails every assertion below with a clear reason.
    window = _load_window()
    assert window["title"] == "VCT Launcher"


def test_data_directory_pins_the_webview_udf() -> None:
    window = _load_window()
    assert window.get("dataDirectory") == "webview", (
        "dataDirectory must pin the WebView2 user-data folder under the app "
        "data dir (Tauri from_config resolves data_local_dir()/<label>/webview; Windows: %LOCALAPPDATA%\\main\\webview); absent → unbounded "
        "default EBWebView location"
    )


def test_additional_browser_args_cap_caches() -> None:
    window = _load_window()
    args = window.get("additionalBrowserArgs")
    assert isinstance(args, str) and args, "additionalBrowserArgs must be a non-empty string"

    assert _DISK_CACHE_SIZE in args, (
        f"{_DISK_CACHE_SIZE} must cap the HTTP disk cache (WebView2Feedback #3243)"
    )
    assert _DISABLE_GPU_SHADER_CACHE in args, (
        f"{_DISABLE_GPU_SHADER_CACHE} must stop GrShaderCache/GPUCache churn (tauri#8145)"
    )
    # wry's default --disable-features must be repeated: a custom arg string
    # replaces wry's defaults entirely, so omitting this silently re-enables
    # the mini-menu / PDF / SmartScreen features.
    assert f"--disable-features={_REQUIRED_DISABLE_FEATURES}" in args, (
        "wry's default --disable-features must be repeated explicitly; custom "
        "additionalBrowserArgs replace wry's defaults (wry-0.55.0 webview2/mod.rs)"
    )
