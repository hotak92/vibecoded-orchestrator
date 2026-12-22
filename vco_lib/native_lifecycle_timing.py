# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Python mirrors of the native local model server's lifecycle timeouts.

Timing contract for the hub-held native local model server and the callers
that drive or stop it. The numbers are Rust's — ONE home,
``launcher/src-tauri/vct-launcher-core/src/services/native_lifecycle_timing.rs``
(``ACTION_CLIENT_TIMEOUT_MS``, ``HUB_STOP_TIMEOUT_MS``) — and this module
holds their Python mirrors, so a slower stop/probe budget in Rust cannot
leave a Python caller timing out while the hub is still legitimately acting.

Pure leaf — standard library only, no ``vco_lib`` import that is not. It
exists because ``install.py`` reads one of these values in-process both
before and after it creates the venv, on whatever interpreter launched it
(``tests/test_v0296_install_pre_venv_is_stdlib_only.py`` and
``tests/test_v0297_install_post_venv_third_party.py``): a module-scope
``requests`` one import away, as ``vco_lib.project_config`` has, crashes a
fresh-clone install. ``vco_lib.project_config`` re-exports these names for
its readers; the values live here and nowhere else in Python.

``tests/test_v0297_service_reconcile.py::test_python_mirrors_match_the_rust_lifecycle_timeouts``
reads the Rust file, evaluates its constants and compares.
"""

from __future__ import annotations

import math

#: Python mirror of Rust ``native_lifecycle_timing::ACTION_CLIENT_TIMEOUT``
#: (327_500 ms — three tree stops, three probes, two spawn allowances, two
#: preset writes, two `launch paths` runs, two deferral payloads, the bounded
#: runner's overhead around each of those six runs, and the margin). MUST
#: MATCH that constant: its own computed timing test locks the numbers in
#: Rust. Used only for native service actions whose legitimate stop/restart
#: sequence exceeds 5 s.
NATIVE_ACTION_CLIENT_TIMEOUT_S: float = 327.5

#: Python mirror of Rust ``native_lifecycle_timing::HUB_STOP_TIMEOUT``
#: (``HUB_STOP_TIMEOUT_MS``, 356_500 ms). MUST MATCH that constant: the time
#: `vct-hub --stop` waits for the hub to exit — an in-flight native action
#: releases the hub's supervisor, then the hub stops its final child — on
#: every OS: the hub runs that sequence for SIGTERM (Unix) and for its
#: shutdown request (Windows). No caller may cut that wait shorter and
#: report the hub as stuck while it is still stopping.
HUB_STOP_TIMEOUT_S: float = 356.5

#: Python mirror of Rust ``native_lifecycle_timing::SHUTDOWN_REQUEST_MS``
#: (3_000 ms — the bound of EACH step of the shutdown request: connect, write,
#: read; counted once in the stop's budget). MUST MATCH that constant.
SHUTDOWN_REQUEST_S: float = 3.0

#: Python mirror of Rust ``native_lifecycle_timing::HUB_STOP_CLI_BOUND_MS``
#: (361_500 ms — the shutdown request, the hub-stop wait, and the
#: confirmation after a last-resort termination of a hub that outlived that
#: wait). MUST MATCH that constant: what ONE ``vct-hub --stop`` can spend
#: inside itself, on Windows.
HUB_STOP_CLI_BOUND_S: float = 361.5

#: Subprocess bound for one `vct-hub --stop` run: the CLI's own whole bound
#: (rounded up — it is not a whole second) plus the process spawn and the
#: lockfile, port and token reads that precede the request inside the CLI.
#: Every Python caller that runs the CLI bounds it with this, never a
#: literal: the CLI returns by itself once its wait has run out.
HUB_STOP_CLI_TIMEOUT_S: int = math.ceil(HUB_STOP_CLI_BOUND_S) + 5
