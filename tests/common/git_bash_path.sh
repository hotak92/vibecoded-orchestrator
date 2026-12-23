# shellcheck shell=bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# BASH_ENV of a Git Bash a test starts on Windows (tests/common/windows_shell.py):
# Git's starter puts its own folders in front of the PATH the test made.
PATH="$VCO_TEST_PATH_FIRST:$PATH"
