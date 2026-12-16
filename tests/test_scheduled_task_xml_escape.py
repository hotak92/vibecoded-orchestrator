# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# Scheduled Task <UserId> regression tests. The task identity is the current
# process token's SID, not USERDOMAIN/USERNAME (which can be WORKGROUP\user in
# SSH/service sessions). Rendering is tested directly; no real task is
# registered and schtasks.exe is never invoked.

from __future__ import annotations

import importlib.util
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest


# ── Test fixture helpers ────────────────────────────────────────────────


def _load_install_module():
    """Load install.py as a module for direct function access."""
    repo_root = Path(__file__).resolve().parent.parent
    install_path = repo_root / "install.py"
    spec = importlib.util.spec_from_file_location("install_under_test", install_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(repo_root))
    try:
        spec.loader.exec_module(mod)
    finally:
        if sys.path and sys.path[0] == str(repo_root):
            sys.path.pop(0)
    return mod


@pytest.fixture(scope="module")
def install_mod():
    return _load_install_module()


@pytest.fixture(autouse=True)
def windows_sid(install_mod, monkeypatch):
    """Render tests stub only SID acquisition; the direct helper test lives in
    test_boot_service_shared.py and exercises the real shared-helper call."""
    sid = "S-1-5-21-111-222-333-1001"
    monkeypatch.setattr(install_mod._boot_service, "windows_user_id", lambda: sid)
    return sid


@pytest.fixture
def fake_install_root(tmp_path, install_mod, monkeypatch):
    """Set up a minimal install root with the Task XML template + state dir."""
    repo_root = Path(install_mod.__file__).resolve().parent
    src_template = repo_root / "templates" / "windows" / "claude-mcp-containers.task.xml.template"
    if not src_template.exists():
        pytest.skip("Task XML template not present in this checkout")
    dest_templates = tmp_path / "templates" / "windows"
    dest_templates.mkdir(parents=True, exist_ok=True)
    dest_template = dest_templates / "claude-mcp-containers.task.xml.template"
    dest_template.write_text(src_template.read_text(encoding="utf-8"), encoding="utf-8")

    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "launch-claude-mcp-stack.ps1").write_text(
        "# stub for tests", encoding="utf-8",
    )

    real_read_template = install_mod._read_template

    def _patched_read_template(rel_path):
        candidate = tmp_path / rel_path
        if candidate.exists():
            return candidate.read_text(encoding="utf-8")
        return real_read_template(rel_path)

    monkeypatch.setattr(install_mod, "_read_template", _patched_read_template)
    return tmp_path


def _materialized_user_id(install_mod, fake_install_root):
    install_mod._materialize_boot_service_windows(
        install_path=fake_install_root,
        working_dir=fake_install_root,
    )
    rendered_path = fake_install_root / "state" / "installed_boot_task.xml"
    rendered = rendered_path.read_text(encoding="utf-8")
    root = ET.fromstring(rendered)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    found = root.find(".//t:UserId", ns)
    if found is None:
        found = root.find(".//UserId")
    assert found is not None, "<UserId> element not found in rendered XML"
    return found.text, rendered


# ── Tests ───────────────────────────────────────────────────────────────


def test_task_user_id_is_sid_even_with_hostile_account_env(
    install_mod, fake_install_root, windows_sid, monkeypatch,
):
    monkeypatch.setenv("USERDOMAIN", "ACME&CO")
    monkeypatch.setenv("USERNAME", "bob<test>")
    monkeypatch.setenv("USER", "carol&dave")

    user_id, rendered = _materialized_user_id(install_mod, fake_install_root)

    assert user_id == windows_sid
    assert "ACME&CO" not in rendered
    assert "bob<test>" not in rendered
    assert "carol&dave" not in rendered


def test_task_xml_remains_parseable_with_plain_environment(
    install_mod, fake_install_root, windows_sid, monkeypatch,
):
    monkeypatch.setenv("USERDOMAIN", "WORKGROUP")
    monkeypatch.setenv("USERNAME", "martino")

    user_id, _ = _materialized_user_id(install_mod, fake_install_root)

    assert user_id == windows_sid
