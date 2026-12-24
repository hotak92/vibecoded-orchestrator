# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Compatibility shim for pre-v0.2.111 ``vco_lib.ollama_pull`` importers.

Kept permanently: a project's installed hooks are refreshed by its own bundle
update, not by the orchestrator update, so an older hook can still run
``python -m vco_lib.ollama_pull`` against a newer orchestrator. Pinned by
``tests/test_v02100_local_models_ops.py``.
"""
from vco_lib.local_models_ops import *  # noqa: F403
from vco_lib.local_models_ops import main as _main

if __name__ == "__main__":
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    raise SystemExit(_main())
