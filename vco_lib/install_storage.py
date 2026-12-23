# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Persist install's Step 3b storage choice (PR-28; v0.2.111 P8 fix 3).

Moved out of ``install.py`` (the monolith may only shrink). The step runs
BEFORE install creates the venv, on the interpreter running ``install.py``,
so everything here is standard library plus the checkout's ``vco_lib``:

* the launcher CLI (``vct-launcher --set-storage-config``) is handed this
  interpreter (``--python``) so its local-model-files guard can ask
  ``vco_lib`` before the venv exists;
* a CLI REFUSAL (:data:`STORAGE_CLI_REFUSED_EXIT`) is a verdict: nothing is
  recorded, and the Python fallback is never used to write it anyway;
* the Python fallback (no binary, or a crashed one) applies the same
  refusal (:func:`storage_choice_refusals`) before it writes ``storage.toml``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = ["STORAGE_CLI_REFUSED_EXIT", "persist_storage_choice", "storage_choice_refusals"]

#: ``vct-launcher --set-storage-config`` exit code for a choice it REFUSED
#: (a validation verdict, not a crash). MUST MATCH ``STORAGE_CLI_REFUSED_EXIT``
#: in ``launcher/src-tauri/src/lib.rs`` (pinned by
#: ``storage_cli_refused_exit_matches_install_storage`` there).
STORAGE_CLI_REFUSED_EXIT = 3

_REFUSED_HINT = "  [storage] choose another location in the launcher's Settings -> Storage."


def storage_choice_refusals(choice: dict, install_root: Path) -> list[str]:
    """Why a bind choice cannot be used: a path that overlaps the local model
    files directory install mounts (``provision_wire.bind_path_refusals``, the
    rule the launcher applies too). Stdlib only."""
    if choice.get("mode") != "bind":
        return []
    from vco_lib.local_model_server import provision_wire as _pw

    paths = list((choice.get("bind_paths") or {}).values())
    return _pw.bind_path_refusals(Path(install_root) / "infrastructure", paths)


def persist_storage_choice(
    choice: dict,
    install_root: Path,
    *,
    ensure_binary: Callable[..., Optional[Path]],
    write_direct: Callable[[dict], Path],
    run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
) -> str:
    """Persist the user's storage choice. Returns which path was used:
    ``launcher-cli``, ``python-fallback``, ``deferred``, ``refused`` or
    ``failed``. Soft-fail throughout — never abort install over a missed
    write, and never record a choice the launcher refused.

    ``ensure_binary(install_root, prefer_only_bundled=True)`` resolves the
    bundled launcher (``None``: none on disk); ``write_direct(choice)`` is the
    ``storage.toml`` fallback writer."""
    if choice.get("mode") == "deferred":
        return "deferred"

    # Interactive prompt context: only a bundled binary (no download, no
    # rebuild mid-prompt) — see install.py ``_ensure_launcher_binary``.
    binary = ensure_binary(install_root, prefer_only_bundled=True)
    if binary is not None:
        cmd: list[str] = [str(binary), "--set-storage-config", choice["mode"],
                          "--python", sys.executable]
        for service, path in (choice.get("bind_paths") or {}).items():
            cmd.extend(["--bind-path", f"{service}={path}"])
        try:
            result = run(cmd, capture_output=True, **_text_kwargs(), timeout=30)
            if result.returncode == 0:
                return "launcher-cli"
            if result.returncode == STORAGE_CLI_REFUSED_EXIT:
                # A verdict, not a crash: writing it through the fallback
                # below would record a layout the launcher refuses to apply.
                print("  [storage] the storage choice was refused and not saved: "
                      f"{(result.stderr or '').strip()}")
                print(_REFUSED_HINT)
                return "refused"
            print(f"  [storage] warning: launcher CLI exited {result.returncode}: "
                  f"{(result.stderr or '').strip()}")
            # Fall through to the fallback so the decision is still recorded
            # when the launcher binary is broken.
        except (subprocess.SubprocessError, OSError) as e:
            print(f"  [storage] warning: launcher CLI failed: {e}")

    # The fallback applies the same models-directory refusal the launcher
    # does, so a broken or missing binary cannot launder a refused layout.
    refusals = storage_choice_refusals(choice, install_root)
    if refusals:
        for why in refusals:
            print(f"  [storage] the storage choice was refused and not saved: {why}")
        print(_REFUSED_HINT)
        return "refused"
    try:
        target = write_direct(choice)
        print(f"  [storage] wrote {target}")
        return "python-fallback"
    except (OSError, ValueError) as e:
        print(f"  [storage] warning: could not write storage.toml: {e}")
        return "failed"
