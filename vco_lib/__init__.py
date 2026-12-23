# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""vco_lib — single source of truth for VibeCoded Tools project init/update.

Modules:
    project_init — sanitization, schema definitions, collection-name
                   derivation, drift detection, rebuild dispatch.

This package is callable both from Python (`import vco_lib.project_init`)
and from Rust (subprocess: `python -m vco_lib.project_init <subcommand>`).
"""

import sys as _sys

if _sys.platform == "win32":
    # A user-configured ``localhost`` address must not cost two seconds per
    # connection (the module says how). Linux and macOS refuse a closed
    # loopback port at once: nothing to change there.
    from vco_lib import loopback_address as _loopback_address

    _loopback_address.install()
    if _sys.argv[:1] == ["-m"]:
        # ``python -m vco_lib.<module>``: this import runs before the module.
        # A character the ANSI code page lacks (an arrow in a --help text) must
        # not end the command.
        from vco_lib import console_text as _console_text

        _console_text.never_fail_on_a_character()
        # Messages go to a reader that takes UTF-8 (the launcher) or the OEM
        # code page (PowerShell): a dash in the ANSI one is garbage to both.
        _console_text.harden_stdio(("stderr",))
