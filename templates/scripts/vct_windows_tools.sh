# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# shellcheck shell=bash
# OS-EXEMPT-PARITY: Git Bash on Windows only; the .ps1 scripts parse JSON themselves.
# vct_windows_tools.sh - `python3` and `jq` for the resolver scripts under Git
# Bash. Sourced by them on Windows only, never executed (no shebang).
#
# WHY (v0.2.113): these scripts parse the hub's JSON with `jq`, else with
# `python3`. Git Bash brings no jq, and on Windows the only `python3` on PATH is
# usually the Microsoft Store stub, which prints "Python was not found" and
# exits: a key was reported missing, and the collection check answered `write`
# for a collection the project may only read. The interpreter is found by the
# ONE rule the hooks use (_lib/find-python.sh: the VCO venv, `py -3`, then PATH
# without the stub).
#
# Both programs write CR LF on Windows. Each line's CR is taken off again: a
# secret or a level must not end in an invisible character.
#
# There is no .ps1 sibling: the .ps1 scripts parse JSON natively.

__vct_tools_lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../hooks/_lib/find-python.sh"
PY=""
if [ -f "$__vct_tools_lib" ]; then
    # shellcheck source=../hooks/_lib/find-python.sh disable=SC1091
    . "$__vct_tools_lib"
fi
unset __vct_tools_lib
__vct_tools_python="$PY"

if [ -n "$__vct_tools_python" ]; then
    python3() {
        PYTHONIOENCODING=utf-8 "$__vct_tools_python" "$@" | sed 's/\r$//'
        return "${PIPESTATUS[0]}"
    }
else
    python3() { return 127; }  # find-python.sh has said why, on stderr
fi

if command -v jq >/dev/null 2>&1; then
    jq() {
        command jq "$@" | sed 's/\r$//'
        return "${PIPESTATUS[0]}"
    }
fi

# `/c/Users/u/p` -> `C:\Users\u\p`; the resolvers send it to the hub.
native_path() { cygpath -w -- "$1" 2>/dev/null || printf '%s' "$1"; }
