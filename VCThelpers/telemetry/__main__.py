# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""``python -m VCThelpers.telemetry`` — one-shot upload of the queued events.

Run (detached) by the Stop hook session-stop-telemetry-upload.sh/.ps1 with
PYTHONPATH set to the orchestrator root. Lives here rather than as
``python -m VCThelpers.telemetry.uploader``: the package ``__init__`` already
imports ``uploader``, so running that module as ``__main__`` would load it
twice and make runpy print a RuntimeWarning into every upload log.
"""
from __future__ import annotations

import sys

from .uploader import main

sys.exit(main())
