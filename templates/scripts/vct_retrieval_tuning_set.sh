#!/usr/bin/env bash
# Parity: kept in step with vct_retrieval_tuning_set.ps1 (every behaviour
# must match the .ps1 sibling; the atomic-write duplication-provenance
# note below documents the .sh implementation).
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# vct_retrieval_tuning_set.sh — write a single retrieval tuning value
# (or replace the whole block) into <vct_root_dir>/retrieval-tuning.toml.
#
# v0.2.22 Item #13 (2026-05-20). The hub currently has no PUT/POST
# write endpoint for retrieval tuning — the launcher's Tauri command
# is the only authenticated writer surface. Headless callers update the
# TOML file directly with this script; the hub re-reads the file on
# every /config response (no in-memory cache for these values), so the
# next resolver call observes the change immediately. If the launcher
# GUI is open, it polls on focus / load and will catch up.
#
# Validation matches the Rust gate exactly:
#   - every value MUST be a number in [0.0, 1.0]
#   - kg_tier_min < kg_tier_single_chunk < kg_tier_three_chunks
#     < kg_tier_full  (strict)
# Violations exit non-zero WITHOUT writing.
#
# Usage:
#   vct_retrieval_tuning_set.sh --field NAME --value V
#       Set a single field. Other fields are read from the existing
#       file (or the calibrated defaults if the file is absent),
#       validated together, and the whole block is rewritten.
#
#   vct_retrieval_tuning_set.sh --reset
#       Reset the whole block to the calibrated defaults.
#
# Exit codes:
#   0  success
#   1  write failed (disk error)
#   2  validation failed (out-of-range / ordering)
#   4  unknown field name
#   64 usage error
#
# F-9 (v0.2.75): this .sh is the REFERENCE for the exit-code contract. The
# .ps1 sibling used to declare [ValidateSet]/Mandatory on -Field/-Value, so
# PowerShell's binder turned an unknown-field / missing-arg into a
# terminating error (exit 1), never the 4 / 64 emitted here. The sibling was
# brought into line (explicit checks replacing the binding) rather than
# softening this header — see vct_retrieval_tuning_set.ps1's F-9 note.
#
# Note: this script writes the file directly with the same atomic
# tmp+rename posture the Rust writer uses. There is intentionally no
# hub-roundtrip write path — the hub is read-only for these values
# in v0.2.22. A future revision can add a /api/v1/retrieval_tuning
# PUT endpoint without changing the file format.
#
# v0.2.114: the file holds two sets of the four KG tiers — kg_tier_* for
# the default embedding family and kg_tier_*_arctic for the arctic model —
# each validated on its own. --reset resets BOTH sets (the launcher panel's
# reset touches only the active profile's set). Search reads the values from
# the projected KG_TIER_* / KG_TIER_*_ARCTIC env, which this script does not
# rewrite: they reach the projects at the next env re-projection (a save in
# the panel, Preferences → "Re-render env for all projects", or an Update
# bundle). The retired code_graph_score_floor field is superseded by the
# code-graph post-rerank floor (Preferences → Code graph search floors); it is
# not written any more and an old file that has it is read without it.

set -euo pipefail

# Windows (Git Bash): a real Python and jq without CR (the file says why).
case "$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*)
        # shellcheck source=vct_windows_tools.sh disable=SC1091
        . "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/vct_windows_tools.sh"
        ;;
esac

err() { printf '[vct-retrieval-tuning] %s\n' "$*" >&2; }

# Canonical field set (matches the Rust struct and the FE panel).
# Ordering MATTERS — we use it both for argv validation and for the
# rewritten file's stable field order.
_FIELDS=(
    kg_tier_min
    kg_tier_single_chunk
    kg_tier_three_chunks
    kg_tier_full
    kg_tier_min_arctic
    kg_tier_single_chunk_arctic
    kg_tier_three_chunks_arctic
    kg_tier_full_arctic
)

# Defaults from knowledge/concepts/score-driven-retrieval-tiers.md.
# DO NOT CHANGE without updating Rust + Svelte panel in lockstep.
_DEFAULT_kg_tier_min=0.42
_DEFAULT_kg_tier_single_chunk=0.55
_DEFAULT_kg_tier_three_chunks=0.65
_DEFAULT_kg_tier_full=0.75
_DEFAULT_kg_tier_min_arctic=0.3
_DEFAULT_kg_tier_single_chunk_arctic=0.45
_DEFAULT_kg_tier_three_chunks_arctic=0.56
_DEFAULT_kg_tier_full_arctic=0.68

usage() {
    cat >&2 <<EOF
Usage:
  $0 --field NAME --value V
  $0 --reset

Fields: kg_tier_min, kg_tier_single_chunk, kg_tier_three_chunks,
        kg_tier_full, and the same four ending in _arctic
        (the set the arctic embedding model uses)

--reset resets both sets. The projects pick the values up at the next env
re-projection (Preferences > "Re-render env for all projects").

Exit codes:
  0  success
  1  disk error
  2  validation failed (out-of-range / ordering)
  4  unknown field name
  64 usage error
EOF
}

# ── Field-name validator ────────────────────────────────────────────────
is_known_field() {
    local needle="$1"
    for f in "${_FIELDS[@]}"; do
        if [[ "$f" == "$needle" ]]; then
            return 0
        fi
    done
    return 1
}

# ── TOML file path ──────────────────────────────────────────────────────
toml_path() {
    local state_dir="${VCT_STATE_DIR:-$HOME/.vct}"
    printf '%s/retrieval-tuning.toml\n' "$state_dir"
}

# ── Validate + write (python3 mandatory — TOML in pure bash is fragile) ─
write_full_block() {
    # Arguments: the values in _FIELDS order.
    local target
    target=$(toml_path)

    if ! command -v python3 >/dev/null 2>&1; then
        err "python3 required for write (TOML formatting); not on PATH"
        return 1
    fi

    VCT_TUNING_TARGET="$target" \
    VCT_TUNING_FIELDS="$(IFS=,; printf '%s' "${_FIELDS[*]}")" \
    VCT_TUNING_VALUES="$(IFS=,; printf '%s' "$*")" \
    python3 - <<'PY'
import math, os, sys, tempfile

target = os.environ['VCT_TUNING_TARGET']
names = os.environ['VCT_TUNING_FIELDS'].split(',')
parts = os.environ['VCT_TUNING_VALUES'].split(',')
if len(parts) != len(names):
    sys.stderr.write(f'[vct-retrieval-tuning] internal: expected {len(names)} values\n')
    sys.exit(2)
try:
    vals = dict(zip(names, (float(p) for p in parts)))
except ValueError as e:
    sys.stderr.write(f'[vct-retrieval-tuning] non-numeric value: {e}\n')
    sys.exit(2)

# Range check.
for name, v in vals.items():
    if not math.isfinite(v):
        sys.stderr.write(f'[vct-retrieval-tuning] {name} is not finite\n')
        sys.exit(2)
    if not (0.0 <= v <= 1.0):
        sys.stderr.write(
            f'[vct-retrieval-tuning] {name}={v} not in [0, 1]\n'
        )
        sys.exit(2)

# Strict ordering within each set (the two sets are independent).
base = ['kg_tier_min', 'kg_tier_single_chunk', 'kg_tier_three_chunks', 'kg_tier_full']
for tier_set in (base, [f'{n}_arctic' for n in base]):
    for lo, hi in zip(tier_set, tier_set[1:]):
        if not (vals[lo] < vals[hi]):
            sys.stderr.write(
                f'[vct-retrieval-tuning] {lo} ({vals[lo]}) must be < {hi} ({vals[hi]})\n'
            )
            sys.exit(2)

body = ''.join(f'{name} = {vals[name]}\n' for name in names)

os.makedirs(os.path.dirname(target), exist_ok=True)
# Atomic write: tmp + rename. Same posture as the Rust writer.
# DOCUMENTED COPY of vco_lib.atomic.atomic_write_text (v0.2.92 duplication-
# merge, PLAN-EXTENSION §3.13): this heredoc runs under whatever python3 is
# on PATH with NO orchestrator root resolved, so vco_lib is unreachable
# here. Pinned by tests/test_v0292_atomic_one_home.py.
fd, tmp = tempfile.mkstemp(
    prefix='retrieval-tuning.', suffix='.tmp',
    dir=os.path.dirname(target),
)
try:
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(body)
    os.replace(tmp, target)
except Exception as e:
    try:
        os.remove(tmp)
    except OSError:
        pass
    sys.stderr.write(f'[vct-retrieval-tuning] write failed: {e}\n')
    sys.exit(1)
PY
    return $?
}

# Read the existing TOML (or defaults if absent / unreadable). Pure
# python3, mirrors the get script's fallback reader. Outputs the
# values space-separated on stdout in the canonical _FIELDS order.
read_existing_or_defaults() {
    if ! command -v python3 >/dev/null 2>&1; then
        # No python3: emit defaults verbatim.
        local f var out=()
        for f in "${_FIELDS[@]}"; do
            var="_DEFAULT_${f}"
            out+=("${!var}")
        done
        printf '%s\n' "${out[*]}"
        return 0
    fi
    VCT_TUNING_PATH="$(toml_path)" python3 - <<'PY'
import os, sys
path = os.environ['VCT_TUNING_PATH']
defaults = {
    'kg_tier_min': 0.42,
    'kg_tier_single_chunk': 0.55,
    'kg_tier_three_chunks': 0.65,
    'kg_tier_full': 0.75,
    'kg_tier_min_arctic': 0.3,
    'kg_tier_single_chunk_arctic': 0.45,
    'kg_tier_three_chunks_arctic': 0.56,
    'kg_tier_full_arctic': 0.68,
}
parsed = {}
try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib  # type: ignore
    except ImportError:
        tomllib = None
if tomllib is not None and os.path.exists(path):
    try:
        with open(path, 'rb') as f:
            parsed = tomllib.load(f)
    except Exception:
        parsed = {}
# Unknown keys (the retired code_graph_score_floor) are ignored.
print(' '.join(str(parsed.get(k, defaults[k])) for k in defaults))
PY
}

# ── Main ────────────────────────────────────────────────────────────────
main() {
    if [[ $# -lt 1 ]]; then
        usage
        exit 64
    fi

    local field="" value="" reset=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -h|--help)
                usage
                exit 0
                ;;
            --reset)
                reset=1
                shift
                ;;
            --field)
                if [[ $# -lt 2 || -z "${2:-}" ]]; then
                    err "--field requires NAME"
                    exit 64
                fi
                field="$2"
                shift 2
                ;;
            --value)
                if [[ $# -lt 2 || -z "${2:-}" ]]; then
                    err "--value requires V"
                    exit 64
                fi
                value="$2"
                shift 2
                ;;
            *)
                err "unknown option: $1"
                exit 64
                ;;
        esac
    done

    if [[ $reset -eq 1 ]]; then
        if [[ -n "$field" || -n "$value" ]]; then
            err "--reset is mutually exclusive with --field / --value"
            exit 64
        fi
        local f var defaults=()
        for f in "${_FIELDS[@]}"; do
            var="_DEFAULT_${f}"
            defaults+=("${!var}")
        done
        write_full_block "${defaults[@]}"
        return $?
    fi

    if [[ -z "$field" || -z "$value" ]]; then
        err "either --reset or both --field NAME --value V required"
        exit 64
    fi
    if ! is_known_field "$field"; then
        err "unknown field: $field"
        exit 4
    fi

    # Read existing values, swap the named field, validate + write.
    local existing
    existing=$(read_existing_or_defaults)
    local -a vals
    read -r -a vals <<<"$existing"
    if [[ ${#vals[@]} -ne ${#_FIELDS[@]} ]]; then
        err "internal: existing-values reader returned ${#vals[@]} values, expected ${#_FIELDS[@]}"
        exit 1
    fi

    # Override the named field. Index lookup mirrors _FIELDS order.
    local i=0 idx=-1
    for f in "${_FIELDS[@]}"; do
        if [[ "$f" == "$field" ]]; then
            idx=$i
            break
        fi
        i=$((i + 1))
    done
    if [[ $idx -lt 0 ]]; then
        err "internal: field $field passed is_known_field but no index"
        exit 1
    fi
    vals[$idx]="$value"

    write_full_block "${vals[@]}"
    return $?
}

main "$@"
