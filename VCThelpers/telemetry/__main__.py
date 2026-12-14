# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""``python -m VCThelpers.telemetry`` — one-shot upload of the queued events.

Run (detached) by the Stop hook session-stop-telemetry-upload.sh/.ps1 with
PYTHONPATH set to the orchestrator root. Lives here rather than as
``python -m VCThelpers.telemetry.uploader``: the package ``__init__`` already
imports ``uploader``, so running that module as ``__main__`` would load it
twice and make runpy print a RuntimeWarning into every upload log.

``python -m VCThelpers.telemetry consent set --rl-data on|off ...`` grants or
withdraws consent categories (consent._main) — the launcher's toggles, for
the same reason a verb here rather than ``-m VCThelpers.telemetry.consent``.
"""
from __future__ import annotations

import sys

if sys.argv[1:2] == ["consent"]:
    from .consent import _main as consent_main

    sys.exit(consent_main(sys.argv[2:]))

from .uploader import main  # noqa: E402 — the upload is the no-argument default

sys.exit(main())
