# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""vco_lib — single source of truth for VibeCoded Tools project init/update.

Modules:
    project_init — sanitization, schema definitions, collection-name
                   derivation, drift detection, rebuild dispatch.

This package is callable both from Python (`import vco_lib.project_init`)
and from Rust (subprocess: `python -m vco_lib.project_init <subcommand>`).
"""

from vco_lib import loopback_address as _loopback_address

# Every VCO process: a user-configured ``localhost`` address must not cost two
# seconds per connection on Windows (the module says how).
_loopback_address.install()
