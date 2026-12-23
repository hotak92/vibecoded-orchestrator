#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# scripts/lib/launcher-arch.sh — which bundled launcher runs on THIS Mac.
#
# The ONE shell home of the macOS architecture -> launcher/dist/<subdir> rule.
# A clone tracks the Apple Silicon binaries, so on an Intel Mac
# launcher/dist/macos-arm64/vct-launcher is on disk and executable but can
# never start there. Callers: start-launcher.command,
# scripts/post-install-launcher.sh, scripts/lib/launcher-metadata.sh and
# launcher/scripts/rebuild-dist-binary.sh. The same mapping in Python and Rust
# is pinned equal by tests/test_launcher_dist_subdir_parity.py.
#
# bash 3.2 (the /bin/bash macOS ships) must be able to source this file.

# launcher_mac_dist_subdir
#   Prints macos-arm64 or macos-x64. `uname -m` answers x86_64 inside a
#   Rosetta shell on Apple Silicon too; hw.optional.arm64 tells the two apart
#   (Intel Macs do not have that key).
launcher_mac_dist_subdir() {
    case "$(uname -m 2>/dev/null || true)" in
        arm64|aarch64) printf '%s\n' "macos-arm64" ;;
        *)
            if [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" = "1" ]; then
                printf '%s\n' "macos-arm64"
            else
                printf '%s\n' "macos-x64"
            fi
            ;;
    esac
}

# launcher_mac_dist_candidates REPO_ROOT
#   One bundled-launcher path per line, in probe order, for this Mac's own
#   architecture only: the flat file the release ships, then the .app bundle
#   rebuild-dist-binary.sh stages. experimental_macOS/ is the pre-v0.2.13
#   Apple Silicon slot, kept as a fallback for old checkouts.
launcher_mac_dist_candidates() {
    local root="$1" sub d
    sub="$(launcher_mac_dist_subdir)"
    for d in "$sub" experimental_macOS; do
        [ "$d" = "experimental_macOS" ] && [ "$sub" != "macos-arm64" ] && continue
        printf '%s\n' \
            "$root/launcher/dist/$d/vct-launcher" \
            "$root/launcher/dist/$d/vct-launcher.app/Contents/MacOS/vct-launcher" \
            "$root/launcher/dist/$d/vct-launcher.app/Contents/MacOS/VCT Launcher"
    done
}
