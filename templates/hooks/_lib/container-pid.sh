# shellcheck shell=bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# _lib/container-pid.sh — may this host call a "running" container dead?
# The ONE rule for ensure-containers and verify-container-ports. MUST MATCH
# _lib/container-pid.ps1 and `container_is_zombie` in
# launcher/src-tauri/src/commands/lifecycle.rs.
#
# After an OOM kill podman can keep saying "running" for a container whose
# main PID is gone. The PID the engine reports proves that ONLY where the
# engine runs on this very host. In a podman machine (macOS, Windows) or on a
# remote engine it is a PID of another kernel: it is never in this host's
# /proc, and asking this host about it (`kill -0`) answers for an unrelated
# process. Judging it there re-created every healthy container at every
# session start. So a container is dead only on positive proof, and anything
# else trusts the engine:
#   - podman (docker's daemon keeps its own state honest), on Linux;
#   - the engine named a PID (0 = it knows of none, no answer = no verdict);
#   - that PID is not in /proc;
#   - the engine is on this very host (vco_engine_is_this_host; asked last, so
#     a healthy container costs no extra engine call).

# vco_container_pid_alive RUNTIME PID :: 1 = proven dead, 0 = alive or not
# judgeable from here.
vco_container_pid_alive() {
    local runtime="${1:-}" pid="${2:-}"
    [ "$runtime" = "podman" ] || return 0
    # uname, not `-d /proc` alone: Git Bash on Windows emulates a /proc.
    [ "$(uname -s 2>/dev/null)" = "Linux" ] && [ -d /proc/self ] || return 0
    case "$pid" in ''|*[!0-9]*) return 0 ;; esac
    [ "$pid" != "0" ] && [ -d "/proc/$pid" ] && return 0
    vco_engine_is_this_host "$runtime" || return 0
    return 1
}

# vco_engine_is_this_host PODMAN :: 0 = its containers are processes of this
# very host. "false" from podman settles it. An old podman does not know the
# field, and a client that goes through the engine's socket (socket activation,
# CONTAINER_HOST) says "true" for the engine next door too; then the engine
# must name this host's own hostname AND kernel. Not under WSL: all its
# distributions share both, and a podman machine there is one of them.
vco_engine_is_this_host() {
    local runtime="$1" kernel here
    [ "$("$runtime" info --format '{{.Host.ServiceIsRemote}}' 2>/dev/null)" = "false" ] && return 0
    kernel="$(uname -r 2>/dev/null)"
    here="$(uname -n 2>/dev/null) $kernel"
    case "$kernel" in ''|*[Mm]icrosoft*) return 1 ;; esac
    [ "$("$runtime" info --format '{{.Host.Hostname}} {{.Host.Kernel}}' 2>/dev/null)" = "$here" ]
}
