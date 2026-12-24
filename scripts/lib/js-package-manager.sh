#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# scripts/lib/js-package-manager.sh — which package manager builds launcher/.
#
# The lockfile that exists decides, not what happens to be on PATH: the repo
# tracks launcher/package-lock.json only, so `pnpm install --frozen-lockfile`
# failed (ERR_PNPM_NO_LOCKFILE) on every machine that had pnpm. Callers:
# scripts/build-bundled-launcher.sh and scripts/post-install-launcher.sh.
# first-install.bat applies the same rule in cmd — MUST MATCH.

# launcher_js_lock_manager DIR
#   Prints the manager DIR's lockfile belongs to. package-lock.json wins over
#   a pnpm-lock.yaml beside it: ours is tracked, and the other (git-ignored) is
#   what an earlier pnpm build left behind. No lockfile at all -> npm.
launcher_js_lock_manager() {
    if [ -f "$1/pnpm-lock.yaml" ] && [ ! -f "$1/package-lock.json" ]; then
        printf '%s\n' "pnpm"
    else
        printf '%s\n' "npm"
    fi
}

# launcher_js_on_path TOOL — a real binary on PATH, not a shell function/alias.
launcher_js_on_path() {
    [ -n "$(type -P "$1" 2>/dev/null || true)" ]
}

# launcher_js_package_manager DIR
#   Prints pnpm or npm, whichever will be used for DIR; npm also stands in for
#   a missing pnpm. Returns 1 with the missing tool named on stderr.
launcher_js_package_manager() {
    local want
    want="$(launcher_js_lock_manager "$1")"
    if launcher_js_on_path "$want"; then
        printf '%s\n' "$want"
    elif launcher_js_on_path npm; then
        printf '%s\n' "npm"
    else
        echo "$want is not on PATH (needed for $1). npm ships with Node.js: https://nodejs.org/ (LTS)" >&2
        return 1
    fi
}

# launcher_js_install PKG_MGR
#   Clean install from the lockfile, in the current directory. `npm ci` (not
#   `npm install`) also removes a node_modules an earlier pnpm build laid out,
#   which `npm install` cannot work on.
launcher_js_install() {
    if [ "$1" = "pnpm" ]; then
        if [ -f pnpm-lock.yaml ]; then pnpm install --frozen-lockfile; else pnpm install; fi
    elif [ -f package-lock.json ]; then
        npm ci
    else
        npm install
    fi
}
