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

from vco_lib import loopback_proxy as _loopback_proxy

# A request to this machine never goes through a proxy, in every VCO process.
_loopback_proxy.install()

if _sys.platform == "win32":
    # A user-configured ``localhost`` address must not cost two seconds per
    # connection (the module says how). Linux and macOS refuse a closed
    # loopback port at once: nothing to change there.
    from vco_lib import loopback_address as _loopback_address

    _loopback_address.install()
