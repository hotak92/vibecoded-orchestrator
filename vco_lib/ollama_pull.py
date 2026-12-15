# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Compatibility shim for pre-v0.2.111 ``vco_lib.ollama_pull`` importers.

Already-installed project hooks invoke this module directly. Remove in v0.2.112.
"""
from vco_lib.local_models_ops import *  # noqa: F403
from vco_lib.local_models_ops import main as _main

if __name__ == "__main__":
    raise SystemExit(_main())
