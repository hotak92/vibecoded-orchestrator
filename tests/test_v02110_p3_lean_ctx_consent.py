# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 P3 — lean-ctx auto-install needs consent (third-party brew tap).

Field report: the installer ran ``brew tap yvgude/lean-ctx && brew install
lean-ctx`` with NO consent in non-interactive / ``--yes`` runs. Tapping a
third-party Homebrew repo is a real side effect, so a silent run must not do
it; only an interactive yes (or a manual install) may.

Red pre-fix: ``_maybe_install_lean_ctx`` installs in silent mode too.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _args(**kw):
    base = dict(yes=False, quiet=False, no_lean_ctx=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _record(monkeypatch):
    calls: list[list[str]] = []

    def _run(argv, **kw):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    return calls, _run


def _no_vendored(monkeypatch):
    import install

    monkeypatch.setattr(install, "_install_vendored_lean_ctx", lambda: None)
    monkeypatch.setattr(
        install.shutil, "which",
        lambda name: "/usr/bin/brew" if name == "brew" else None,
    )
    monkeypatch.setattr(install, "_find_lean_ctx_binary", lambda: "/fake/lean-ctx")


def test_non_interactive_never_taps_the_third_party_repo(monkeypatch):
    import install

    _no_vendored(monkeypatch)
    calls, run = _record(monkeypatch)
    monkeypatch.setattr(install.subprocess, "run", run)
    monkeypatch.setattr(install.sys, "stdin", SimpleNamespace(isatty=lambda: False))

    assert install._maybe_install_lean_ctx(_args()) is None
    assert not any(argv[:2] == ["brew", "tap"] for argv in calls), calls
    assert not any("install" in argv for argv in calls), calls


def test_yes_alone_is_not_consent_for_the_tap(monkeypatch):
    import install

    _no_vendored(monkeypatch)
    calls, run = _record(monkeypatch)
    monkeypatch.setattr(install.subprocess, "run", run)
    # A TTY is present, but --yes means "take defaults", not "tap a third
    # party repo for me".
    monkeypatch.setattr(install.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    assert install._maybe_install_lean_ctx(_args(yes=True)) is None
    assert not any(argv[:2] == ["brew", "tap"] for argv in calls), calls


def test_interactive_consent_still_installs(monkeypatch):
    import install

    _no_vendored(monkeypatch)
    calls, run = _record(monkeypatch)
    monkeypatch.setattr(install.subprocess, "run", run)
    monkeypatch.setattr(install.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda *a, **k: "y")

    assert install._maybe_install_lean_ctx(_args()) == "/fake/lean-ctx"
    assert ["brew", "tap", "yvgude/lean-ctx"] in calls, calls


def test_interactive_decline_skips_the_tap(monkeypatch):
    import install

    _no_vendored(monkeypatch)
    calls, run = _record(monkeypatch)
    monkeypatch.setattr(install.subprocess, "run", run)
    monkeypatch.setattr(install.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")

    assert install._maybe_install_lean_ctx(_args()) is None
    assert calls == [], calls