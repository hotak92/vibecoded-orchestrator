#!/usr/bin/env bash
# Generic pre-ship gate runner — no version baked in.
#
# Runs the pre-ship gates before tagging the next release. Zero inputs
# by default; outputs a pass/fail summary to stdout.
#
# Origin (2026-06-05, post-v0.2.47):
#   v0.2.47 shipped with vct-module.json::version still at 0.2.46 because
#   the pre-ship-check script that would have caught it (v0246-pre-ship-
#   check.sh) was tied to the specific version "0.2.46". Without a v0247-
#   pre-ship-check.sh being authored, the version-pin gate didn't run at
#   all. The launcher then deadlocked the update flow at 300s with a
#   misleading "still building" modal whenever it saw on_disk > source.
#
# Fix design (v0.2.48):
#   - One script, one canonical name (this file).
#   - EXPECTED_VERSION derived from pyproject.toml at runtime (single
#     source of truth) — or overridden via $1 / $EXPECTED_VERSION for
#     testing.
#   - The version-pin lists + checking logic live in ONE place,
#     `scripts/check-version-pins.sh` (also the per-push CI `version-pins`
#     job). Section 4 sources it and calls `vcheck_run_pins`. Add/remove a
#     pinned file THERE, not here.
#   - Version-specific test-file presence checks are intentionally NOT
#     re-introduced — the `pytest tests/` and `cargo test --lib` gates
#     already exercise them; tying gate-presence to a particular release
#     name is what we're moving away from.
#
# Usage:
#   bash scripts/pre-ship-check.sh                  # auto-detect from pyproject.toml
#   bash scripts/pre-ship-check.sh 0.2.49            # override version
#   EXPECTED_VERSION=0.2.49 bash scripts/pre-ship-check.sh
#   Run from a Claude Code agent: use the Bash tool's run_in_background: true.
#   This script waits in a loop (the launcher boot smoke it runs),
#   which VCO's wait guard refuses in the foreground (a loop in a script
#   may wait 5 s in total at most); in the background the completion
#   notification brings the result.
#
# Exit code: 0 = all gates pass, 1 = one or more gates failed.
#
# Requires: gh (GitHub CLI, authenticated), cargo, python3, npm, and xvfb
# (`sudo apt install xvfb`) — the launcher boot smoke (Gate 2b) runs headless
# under xvfb-run exactly as release.yml does; it never opens a window on the
# operator's live desktop (that killed a GNOME/X11 session twice, 2026-09-09).
# The display rule is probed up front so a missing xvfb fails in seconds.
# Run from the repo root.

set -uo pipefail

REPO="hotak92/vibecoded-orchestrator"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# ── Resolve EXPECTED_VERSION ───────────────────────────────────────────
# Priority: $1 (argv) > $EXPECTED_VERSION (env) > pyproject.toml.
# pyproject.toml is the canonical version source for the orchestrator
# (the package definition consumed by `pip install .` + every other
# manifest pin in the repo trails it). Single source of truth means the
# script can never disagree with the actual release.
EXPECTED_VERSION=""
if [ "$#" -ge 1 ] && [ -n "$1" ]; then
    EXPECTED_VERSION="$1"
elif [ -n "${EXPECTED_VERSION:-}" ]; then
    : # already set in env
else
    EXPECTED_VERSION="$(grep -m1 -E '^version = ' "$REPO_ROOT/pyproject.toml" \
        | sed -E 's/^version *= *"([^"]+)".*/\1/')"
fi
if [ -z "$EXPECTED_VERSION" ]; then
    echo "ERROR: could not resolve EXPECTED_VERSION (pyproject.toml unreadable?)" >&2
    exit 2
fi

# ── Preflight: the boot smoke's display rule (ONE home: the smoke script) ──
if ! bash "$SCRIPT_DIR/launcher-boot-smoke.sh" --check-display; then
    echo "ERROR: the launcher boot smoke cannot run headless on this machine — install xvfb (see above); not starting a 20-minute gate that would fail at Gate 2b" >&2
    exit 2
fi

# ── Canonical version-pin lists ─────────────────────────────────────────
# v0.2.57: the pin lists (VERSION_PIN_FILES + WORKSPACE_INHERITED_CRATES)
# AND the checking logic (vcheck_run_pins) now live in ONE place:
# scripts/check-version-pins.sh. Section 4 below sources that file and
# calls vcheck_run_pins, so the per-push CI `version-pins` job and this
# release-time gate run identical logic and can never drift. (Don't
# re-declare the lists here — that would shadow the sourced canonical
# copies and reintroduce the multi-source-of-truth class this fixes.)

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RESET='\033[0m'

pass_count=0
fail_count=0
warn_count=0
declare -a failures=()
declare -a warnings=()

gate_pass() {
    local name="$1"
    printf "${GREEN}[PASS]${RESET} %s\n" "$name"
    pass_count=$((pass_count + 1))
}

gate_fail() {
    local name="$1"
    local detail="${2:-}"
    printf "${RED}[FAIL]${RESET} %s\n" "$name"
    [ -n "$detail" ] && printf "       %s\n" "$detail"
    fail_count=$((fail_count + 1))
    failures+=("$name")
}

gate_warn() {
    local name="$1"
    local detail="${2:-}"
    printf "${YELLOW}[WARN]${RESET} %s\n" "$name"
    [ -n "$detail" ] && printf "       %s\n" "$detail"
    warn_count=$((warn_count + 1))
    warnings+=("$name")
}

check_workflow_last_run() {
    # Returns 0 if the most recent completed run of the workflow ON MAIN
    # is "success", 1 otherwise.  $1 = workflow filename (e.g. ci.yml),
    # $2 = friendly name.
    #
    # v0.2.49 fix: pre-fix this queried the most-recent completed run
    # across ALL branches — which meant a failing Dependabot PR (e.g.
    # `dependabot/npm_and_yarn/launcher/vite-8.0.14`) would block the
    # tag even though main itself was green. The release-discipline
    # rule applies to the release branch + main, not "any branch in
    # the repo". Filter by `--branch main` so the check matches the
    # rule's actual scope.
    #
    # v0.2.76 fix (step22 blind-spot): a workflow that is PR-trigger-only
    # has ZERO completed runs on main, and the pre-fix code routed that
    # empty result to the SAME benign "Could not fetch run status" WARN as
    # a genuine gh-api error. step22 shipped RED on every PR run for ~1
    # month; the main-only query saw zero rows and waved it through as a
    # benign zero-runs WARN. Now we DISTINGUISH the two empty cases:
    #   - gh-api error (non-zero exit)          → LOUD advisory WARN (scope named).
    #   - zero completed runs on main (exit 0)  → FALL BACK to the latest
    #     completed run on ANY branch:
    #       * that run failed/cancelled/timed_out → LOUD WARN naming the
    #         branch+conclusion ("no main run yet but last run FAILED —
    #         investigate before relying on the main-gate"). NOT a hard
    #         FAIL: a non-main red (e.g. a Dependabot PR) can be unrelated.
    #       * that run succeeded                 → informational zero-runs WARN.
    #       * no runs anywhere / any-branch gh error → informational WARN.
    # Cross-workflow-generic on purpose: helps the NEXT PR-only workflow too.
    local wf="$1"
    local name="$2"
    local conclusion rc
    conclusion="$(gh run list \
        --repo "$REPO" \
        --workflow "$wf" \
        --branch main \
        --status completed \
        --limit 1 \
        --json conclusion \
        --jq '.[0].conclusion' 2>/dev/null)"
    rc=$?
    if [ "$rc" -ne 0 ]; then
        # gh itself failed (auth, network, unknown workflow) — this is NOT
        # a confirmation of zero runs. Keep the loud-advisory posture.
        gate_warn "$name" \
            "LOUD ADVISORY — could not query main runs of $wf (gh exit $rc). This is NOT a confirmation the workflow is green. Fix: gh auth status, then re-run this gate."
    elif [ "$conclusion" = "success" ]; then
        gate_pass "$name"
    elif [ -n "$conclusion" ]; then
        # A completed main run exists and it was not "success".
        gate_fail "$name" "Last run conclusion on main: $conclusion"
    else
        # Zero completed runs on main (gh succeeded, returned no rows).
        # Fall back to the latest COMPLETED run on ANY branch so a PR-only
        # workflow that is silently red does not slip through as benign.
        _check_workflow_any_branch_fallback "$wf" "$name"
    fi
}

_check_workflow_any_branch_fallback() {
    # Helper for check_workflow_last_run: called only when a workflow has
    # ZERO completed runs on main. Inspects the most-recent COMPLETED run
    # on ANY branch and emits a LOUD WARN if that run was red, so a
    # PR-trigger-only workflow that has never run on main but is failing on
    # every PR is visible to a human instead of waved through.
    #   $1 = workflow filename, $2 = friendly name.
    local wf="$1"
    local name="$2"
    local any_json any_rc any_conclusion any_branch
    # --status completed so an in-progress dispatch doesn't yield an empty
    # conclusion; --json conclusion,headBranch to name the offending branch.
    any_json="$(gh run list \
        --repo "$REPO" \
        --workflow "$wf" \
        --status completed \
        --limit 1 \
        --json conclusion,headBranch \
        --jq '.[0] | [(.conclusion // ""), (.headBranch // "")] | join("|")' 2>/dev/null)"
    any_rc=$?
    if [ "$any_rc" -ne 0 ]; then
        gate_warn "$name" \
            "No completed run on main yet; LOUD ADVISORY — could not query any-branch runs of $wf (gh exit $any_rc) to cross-check. Re-run after: gh auth status."
        return
    fi
    any_conclusion="${any_json%%|*}"
    any_branch="${any_json#*|}"
    if [ -z "$any_conclusion" ]; then
        # No completed runs anywhere (brand-new workflow that has never
        # finished a run). Informational only — nothing red to point at.
        gate_warn "$name" \
            "No completed runs found on any branch for $wf yet (workflow may have just landed; let it run before relying on the main-gate)."
    elif [ "$any_conclusion" = "success" ]; then
        # Latest any-branch run is green — zero main runs is genuinely
        # just "hasn't run on main yet". Informational.
        gate_warn "$name" \
            "No completed run on main yet; latest run (on ${any_branch:-unknown}) was success. Informational — will become a real green/red assertion once it runs on main."
    else
        # Latest any-branch run is RED. Loud — a human must look. NOT a
        # hard FAIL (a non-main red can be an unrelated Dependabot PR).
        gate_warn "$name" \
            "LOOK HERE — this workflow has NO main run yet but its last run (on ${any_branch:-unknown}) concluded ${any_conclusion}. INVESTIGATE before relying on the main-gate: a PR-only workflow can be red on every PR while the main-only query waves it through as benign."
    fi
}

echo ""
echo "============================================================"
echo " Pre-ship gate check — v${EXPECTED_VERSION}"
echo " Repo: $REPO"
echo " Date: $(date -u '+%Y-%m-%d %H:%M UTC')"
echo "============================================================"
echo ""

cd "$REPO_ROOT"

# Resolve a Python interpreter that has pytest installed. Probe order:
#  1. $PYTEST env override (explicit user choice).
#  2. ./.venv/bin/python (or python3)            — created by install.py
#  3. ./claude_mcp_servers/.venv/bin/python       — legacy venv path
#  4. ../VCO_dev/.venv/bin/python                 — dev-machine sibling
#                                                   private fork (lets
#                                                   the script work when
#                                                   run from a freshly
#                                                   git-cloned public repo
#                                                   on the same machine).
#  5. `pytest` on PATH if no venv probe matched.
#  6. Bare `python3` (will fail clearly if pytest missing).
_PYTEST_PY=""
_PYTEST_CMD=()
if [ -n "${PYTEST:-}" ]; then
    # User supplied PYTEST — autodetect whether it's a python interpreter
    # (case A: PYTEST=/path/to/venv/bin/python) or a pytest binary (case B:
    # PYTEST=/path/to/venv/bin/pytest). Without this disambiguation, case B
    # would resolve to `pytest -m pytest tests/...` which is a marker filter
    # that matches nothing ("6 deselected" footgun caught in v0.2.45 ship).
    case "$(basename -- "$PYTEST")" in
        pytest|pytest-*|*-pytest) _PYTEST_CMD=("$PYTEST") ;;
        *)                        _PYTEST_PY="$PYTEST" ;;
    esac
elif [ -x ".venv/bin/python" ]; then
    _PYTEST_PY=".venv/bin/python"
elif [ -x ".venv/bin/python3" ]; then
    _PYTEST_PY=".venv/bin/python3"
elif [ -x "claude_mcp_servers/.venv/bin/python" ]; then
    _PYTEST_PY="claude_mcp_servers/.venv/bin/python"
elif [ -x "../VCO_dev/.venv/bin/python" ]; then
    _PYTEST_PY="../VCO_dev/.venv/bin/python"
elif command -v pytest >/dev/null 2>&1; then
    _PYTEST_PY=""  # use bare `pytest`
else
    _PYTEST_PY="python3"
fi
if [ ${#_PYTEST_CMD[@]} -eq 0 ]; then
    if [ -n "$_PYTEST_PY" ]; then
        _PYTEST_CMD=("$_PYTEST_PY" -m pytest)
    else
        _PYTEST_CMD=(pytest)
    fi
fi

# Resolve the cargo invocation that satisfies the workspace MSRV.
# launcher/src-tauri depends on crates (e.g. sysinfo 0.39+) that require
# rustc 1.95. On machines where the system `cargo` is older (e.g. snap
# 1.94.1) but `rustup run 1.95` is available, prefer rustup. Falls back
# to system cargo when rustup is not installed or 1.95 not present (CI
# containers ship 1.95 as the system cargo, so the fallback is fine).
if command -v rustup >/dev/null 2>&1 && rustup toolchain list 2>/dev/null | grep -q "^1\.95"; then
    _CARGO=(rustup run 1.95 cargo)
else
    _CARGO=(cargo)
fi

# ── Section 1: Local build gates ─────────────────────────────────────────────
echo "--- Local build gates ---"

# Gate 1: Cargo.toml version matches expected
CARGO_VER="$(grep -m1 '^version = ' launcher/src-tauri/Cargo.toml \
    | sed -E 's/^version *= *"([^"]+)".*/\1/')"
if [ "$CARGO_VER" = "$EXPECTED_VERSION" ]; then
    gate_pass "Cargo.toml version = $EXPECTED_VERSION"
else
    gate_fail "Cargo.toml version = $EXPECTED_VERSION" "Found: $CARGO_VER (bump before tagging)"
fi

# Gate 2: cargo test --lib (unit tests).
echo "  [running cargo test --lib (keychain-safe)...]"
# v0.2.94: the Rust interpreter ladder has no bare PATH rung any more, so a
# cargo run resolves `python -m vco_lib.*` spawns ONLY through $VCT_VENV, an
# install-root env var, or a venv above the test binary. CI provides exactly
# one channel — `VCT_VENV` at a checkout venv (ci.yml, Rust job). This leg
# MUST match CI: the maintainer's ambient VCT_INSTALL_ROOT / VCT_ORCHESTRATOR_ROOT
# (a live install) made the hub's hook-enforcement tests pass locally while
# the runner refused with `no_python` (f21e918b). So: unset the ambient
# roots and point VCT_VENV at the interpreter this gate already pins for
# pytest (the ladder accepts an interpreter path). No qualifying interpreter
# → the leg fails here, as it would on CI, instead of passing by accident.
_LADDER_ENV=(env -u VCT_INSTALL_ROOT -u VCT_ORCHESTRATOR_ROOT)
if [ -n "$_PYTEST_PY" ] && [ -x "$_PYTEST_PY" ]; then
    _LADDER_ENV+=("VCT_VENV=$(cd "$(dirname "$_PYTEST_PY")" && pwd)/$(basename "$_PYTEST_PY")")
else
    _LADDER_ENV+=(-u VCT_VENV)
fi
if "${_LADDER_ENV[@]}" bash scripts/test-keychain-safe.sh > /tmp/preship-cargo-test.log 2>&1; then
    gate_pass "cargo test --lib (keychain-safe)"
else
    gate_fail "cargo test --lib (keychain-safe)" "See /tmp/preship-cargo-test.log"
fi

# Gate 2b (v0.2.97): vct-cli is a SEPARATE Cargo workspace
# (launcher/tools/vct-cli, not a member of launcher/src-tauri's workspace), so
# the run above never builds or tests it. CI runs it explicitly
# (.github/workflows/ci.yml, "cargo test (vct-cli sub-workspace)"); this leg
# MUST match that step, or a vct-cli regression passes here and fails there.
echo "  [running cargo test (vct-cli sub-workspace)...]"
if cargo test --tests --manifest-path launcher/tools/vct-cli/Cargo.toml \
        -- --test-threads=1 > /tmp/preship-vct-cli-test.log 2>&1; then
    gate_pass "cargo test (vct-cli sub-workspace)"
else
    gate_fail "cargo test (vct-cli sub-workspace)" "See /tmp/preship-vct-cli-test.log"
fi

# Gate 2d (v0.2.97): the hook-parity workflow's two jobs (.github/workflows/
# hook-parity.yml). A release branch is PR'd into main, so CI runs the parity
# check with GITHUB_BASE_REF=main; this leg MUST match that, or a .sh edited
# without its .ps1 sibling passes here and fails the PR.
echo "  [running hook OS-parity + set-directive checks...]"
if GITHUB_BASE_REF=main python3 .github/scripts/check_hook_parity.py > /tmp/preship-hook-parity.log 2>&1 \
        && python3 .github/scripts/check_hook_set_directives.py >> /tmp/preship-hook-parity.log 2>&1; then
    gate_pass "hook OS-parity + set-directive checks"
else
    gate_fail "hook OS-parity + set-directive checks" "See /tmp/preship-hook-parity.log"
fi

# Gate 2c (v0.2.90): launcher boot smoke. The v0.2.89 binary panicked in
# setup() (bare tokio::spawn on the main thread — no reactor context) and
# died before the window existed; cargo test is structurally blind to that
# class because #[tokio::test] supplies the reactor setup() lacks. Build a
# DEBUG binary (committed dist/ stays untouched — Gate 3's freshness
# contract) and assert setup() COMPLETES (the "[vct] setup complete"
# milestone) in an isolated HOME + private D-Bus. Debug profile note: with
# devUrl configured the webview points at a dead dev server, but
# setup()/boot-resume — where this class lives — runs identically to the
# release binary.
echo "  [running launcher boot smoke (debug build + setup-complete wait)...]"
if (cd launcher/src-tauri && cargo build -p vct-launcher-temp) > /tmp/preship-boot-smoke.log 2>&1 \
    && bash scripts/launcher-boot-smoke.sh \
        launcher/src-tauri/target/debug/vct-launcher-temp 180 \
        >> /tmp/preship-boot-smoke.log 2>&1; then
    gate_pass "launcher boot smoke (setup complete, no panics)"
else
    gate_fail "launcher boot smoke" "See /tmp/preship-boot-smoke.log (exit 3 = no xvfb-run: install xvfb — the smoke never opens a window on the live desktop; CI runs it under Xvfb)"
fi

# Gate 3: pytest
echo "  [running pytest tests/ ...]"
# SHADOW TRAP (v0.2.76 / update-lens): prepend REPO_ROOT to PYTHONPATH so the
# tests import THIS checkout's vco_lib, not a shadowing editable `pip install -e`
# of vco_lib living elsewhere on the dev machine. Without this, the resolved
# interpreter (a venv that has some OTHER vco_lib editable-installed) imports the
# wrong package and pytest reports false failures — verified live this session:
# 5 spurious failures that vanished once REPO_ROOT was on PYTHONPATH (the same
# commit passes 7170/0/35 with the prepend). The canonical test recipe uses the
# same prepend; the gate must match it or it lies.
#
# SECRET-ENV TRAP (v0.2.78): this script's OWN gh-based gates (CodeQL /
# Dependabot / workflow-green checks) require a real GH_TOKEN in the caller's
# env. But `tests/test_agent_secrets.py::test_exec_injects_env_not_argv`
# asserts `GH_TOKEN not in os.environ` (a secret must reach the child via
# injected env, never leak from the parent). So running pre-ship-check with
# GH_TOKEN set — the normal way, so its gh gates work — would FALSELY fail that
# one pytest, even though CI (which runs pytest with no GH_TOKEN in-env) is
# green. Scrub the secret-shaped resolver vars from the pytest child's env so
# the gate reflects the CI condition, not the launcher's own gh needs. `env -u`
# only unsets for this child; the parent keeps GH_TOKEN for the later gh gates.
# The gate runs in parallel (pytest-xdist, a dev dependency): name the missing
# plugin instead of letting pytest fail on an unrecognised `-n`.
if ! "${_PYTEST_CMD[@]}" -c /dev/null --co -q -p xdist --version >/dev/null 2>&1; then
    gate_fail "pytest tests/" "pytest-xdist is not installed for ${_PYTEST_CMD[*]} — pip install -r requirements-dev.txt"
elif env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN \
    PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:$PYTHONPATH}" "${_PYTEST_CMD[@]}" tests/ -q -n auto --dist loadfile --durations=50 --tb=no > /tmp/preship-pytest.log 2>&1; then
    gate_pass "pytest tests/"
else
    gate_fail "pytest tests/" "See /tmp/preship-pytest.log (cmd: ${_PYTEST_CMD[*]})"
fi

# Gate 3b: pyright (v0.2.76 post-push hotfix — the gate MUST match CI).
# CI's "Python (pyright)" job runs `pyright --warnings` scoped by the
# repo-root pyrightconfig.json and fails on errors. This script had NO
# pyright leg, so a type error (project_init.py, set[Unknown|None] into a
# set[str] parameter) sailed through "Safe to tag" and went red on the
# v0.2.76 push. Resolve pyright from the pytest interpreter's venv bin,
# then PATH; a MISSING binary is a FAIL, not a skip (a blind gate lies —
# the pre-tag-gate-must-match-CI rule).
echo "  [running pyright --warnings ...]"
_PYRIGHT_BIN=""
if [ -n "${_PYTEST_CMD[0]:-}" ] && [ -x "$(dirname "${_PYTEST_CMD[0]}")/pyright" ]; then
    _PYRIGHT_BIN="$(dirname "${_PYTEST_CMD[0]}")/pyright"
elif command -v pyright >/dev/null 2>&1; then
    _PYRIGHT_BIN="$(command -v pyright)"
fi
# Pin the interpreter to the pytest venv (same env CI type-checks against
# after installing requirements) — without it pyright resolves imports
# against the bare system python and reports missing-import noise
# (weaviate etc.) that CI never sees.
_PYRIGHT_PY=""
if [ -n "${_PYTEST_CMD[0]:-}" ] && [ -x "${_PYTEST_CMD[0]}" ]; then
    _PYRIGHT_PY="${_PYTEST_CMD[0]}"
fi
if [ -z "$_PYRIGHT_BIN" ]; then
    gate_fail "pyright --warnings" "pyright not found (venv bin + PATH); CI runs it — install pyright (requirements-dev.txt) so this gate matches CI"
elif "$_PYRIGHT_BIN" --warnings ${_PYRIGHT_PY:+--pythonpath "$_PYRIGHT_PY"} > /tmp/preship-pyright.log 2>&1; then
    gate_pass "pyright --warnings"
else
    gate_fail "pyright --warnings" "See /tmp/preship-pyright.log"
fi

# Gate 3c: ruff (v0.2.94 — the gate MUST match CI). CI's "Python (ruff)" job
# runs `ruff check vco_lib claude_mcp_servers scripts install.py tests
# templates VCThelpers .github/scripts`; tests/ (174 findings) and templates/
# (93, incl. an F821 that killed a shipped CLI's fallback branch) joined the
# gate in v0.2.94 once both were swept, and VCThelpers/ + .github/scripts/
# joined in v0.2.95 at 0 findings (review MINOR-5 — VCThelpers IS shipped
# Python, install.py pre-compiles it; .github/scripts IS gate code, and an
# F841 had sat there unnoticed). The scope rule lives in ci.yml's comment —
# read it before adding or dropping a path. ruff walks a directory for *.py ONLY, so templates/'s .sh/.ps1
# siblings are not linted here — hook-os-parity owns those. The two path lists
# are pinned equal by tests/test_v0294_ruff_gate_paths_parity.py — edit both or
# neither. Resolve ruff from the pytest interpreter's venv bin (the version
# pinned in requirements-dev.txt), then PATH; a MISSING binary is a FAIL, not
# a skip.
echo "  [running ruff check ...]"
_RUFF_BIN=""
if [ -n "${_PYTEST_CMD[0]:-}" ] && [ -x "$(dirname "${_PYTEST_CMD[0]}")/ruff" ]; then
    _RUFF_BIN="$(dirname "${_PYTEST_CMD[0]}")/ruff"
elif command -v ruff >/dev/null 2>&1; then
    _RUFF_BIN="$(command -v ruff)"
fi
if [ -z "$_RUFF_BIN" ]; then
    gate_fail "ruff check (shipped Python + tests + templates)" "ruff not found (venv bin + PATH); CI runs it — install requirements-dev.txt so this gate matches CI"
elif "$_RUFF_BIN" check vco_lib claude_mcp_servers scripts install.py tests templates VCThelpers .github/scripts > /tmp/preship-ruff.log 2>&1; then
    gate_pass "ruff check (shipped Python + tests + templates)"
else
    gate_fail "ruff check (shipped Python + tests + templates)" "See /tmp/preship-ruff.log"
fi

# Gate 4: npm test (svelte-check)
echo "  [running npm run check in launcher/ ...]"
if (cd launcher && npm run check > /tmp/preship-npm-check.log 2>&1); then
    gate_pass "npm run check (svelte-check)"
else
    gate_fail "npm run check (svelte-check)" "See /tmp/preship-npm-check.log"
fi

# Gate 5: npm audit (no critical/high)
echo "  [running npm audit in launcher/ ...]"
# npm audit exits non-zero if vulnerabilities >= moderate by default.
# We only hard-fail on critical/high; moderate is warn.
if (cd launcher && npm audit --audit-level=high > /tmp/preship-npm-audit.log 2>&1); then
    gate_pass "npm audit (no high/critical)"
else
    # Check if it's high/critical or just moderate
    if (cd launcher && npm audit --audit-level=critical > /dev/null 2>&1); then
        gate_warn "npm audit (high vulns found, no critical)" "See /tmp/preship-npm-audit.log"
    else
        gate_fail "npm audit (critical vulns found)" "See /tmp/preship-npm-audit.log"
    fi
fi

# Gate 6: manifest validate (strict mode) + schema-drift check.
echo "  [building validate-manifest + schema-drift check (cmd: ${_CARGO[*]})...]"
if (cd launcher/src-tauri && \
    "${_CARGO[@]}" build -p vct-launcher-core --bin validate-manifest --bin export-schema -q 2>/tmp/preship-manifest-build.log && \
    VCT_LAUNCHER_STRICT_MANIFEST=1 \
    ./target/debug/export-schema --check ../../docs/schemas/vct-module.schema.json > /tmp/preship-schema-drift.log 2>&1); then
    if (cd launcher/src-tauri && \
        VCT_LAUNCHER_STRICT_MANIFEST=1 \
        ./target/debug/validate-manifest \
        vct-launcher-core/tests/fixtures/manifests/*.json > /tmp/preship-manifest-validate.log 2>&1); then
        gate_pass "manifest-validate (strict mode, schema-drift + fixtures)"
    else
        gate_fail "manifest-validate (fixture validation)" "See /tmp/preship-manifest-validate.log"
    fi
else
    gate_fail "manifest-validate (schema-drift or build)" \
        "See /tmp/preship-manifest-build.log and /tmp/preship-schema-drift.log"
fi

# Gate 7: no credential leaks in repo
if [ -f scripts/check-no-secrets.sh ]; then
    echo "  [running check-no-secrets.sh ...]"
    if bash scripts/check-no-secrets.sh > /tmp/preship-secrets.log 2>&1; then
        gate_pass "check-no-secrets.sh"
    else
        gate_fail "check-no-secrets.sh" "See /tmp/preship-secrets.log"
    fi
else
    gate_warn "check-no-secrets.sh" "Script not found — skipping"
fi

# Gate 8: dist binaries present and non-empty for all 3 arches
echo "  [checking dist binaries...]"
dist_ok=1
for arch_bin in \
    "linux-x64/vct-launcher" \
    "linux-x64/vct-hub" \
    "windows-x64/vct-launcher.exe" \
    "windows-x64/vct-hub.exe" \
    "macos-arm64/vct-launcher" \
    "macos-arm64/vct-hub"; do
    path="launcher/dist/$arch_bin"
    if [ ! -f "$path" ] || [ ! -s "$path" ]; then
        echo "  missing or empty: $path"
        dist_ok=0
    fi
done
if [ "$dist_ok" -eq 1 ]; then
    gate_pass "dist binaries present (all 6: launcher+hub x 3 arches)"
else
    gate_fail "dist binaries present" "Run release build or copy from latest release workflow artifacts"
fi

echo ""

# ── Section 2: GitHub CI workflow gates ──────────────────────────────────────
echo "--- GitHub CI workflow gates (last completed run) ---"
echo "  (requires: gh cli authenticated, public repo read access)"

# Gate 9: CI (main)
check_workflow_last_run "ci.yml" "CI workflow (ci.yml) — last run on main"

# Gate 10: Installer Smoke Test
check_workflow_last_run "installer-smoke.yml" "Installer Smoke Test (installer-smoke.yml)"

# Gate 11: Manifest Validate
check_workflow_last_run "manifest-validate.yml" "Manifest Validate (manifest-validate.yml)"

# Gate 12: CodeQL
check_workflow_last_run "codeql.yml" "CodeQL analysis (codeql.yml)"

# Gate 13: Hook parity
check_workflow_last_run "hook-parity.yml" "Hook OS-parity gate (hook-parity.yml)"

# Gate 24: Step22 multi-project access matrix (v0.2.75 P2b).
# Zero-runs behavior (v0.2.76 hardening): when this workflow has no
# completed run on main, check_workflow_last_run no longer emits the
# benign "Could not fetch run status" WARN. It now FALLS BACK to the
# latest completed run on ANY branch and, if that run was red, emits a
# LOUD "LOOK HERE … INVESTIGATE before relying on the main-gate" WARN
# naming the branch+conclusion (still a WARN, not a hard FAIL, since a
# non-main red can be an unrelated Dependabot PR). This closes the blind
# spot that let step22 ship RED on every PR run for ~1 month in v0.2.75
# while the main-only query saw zero rows and waved it through. Once the
# workflow's `push: branches: [main]` trigger lands a completed main run,
# this becomes a real green/red assertion. Generic — every PR-only
# workflow added after this benefits from the same fallback.
check_workflow_last_run "step22-multi-project-access-matrix.yml" "Step22 access matrix (step22-multi-project-access-matrix.yml)"

echo ""

# ── Section 3: Repo-level checks ─────────────────────────────────────────────
echo "--- Repo-level checks ---"

# Gate 14: Allow auto-merge enabled (advisory — owner action, not code gate).
echo "  [checking allow_auto_merge repo setting...]"
AUTO_MERGE="$(gh api "/repos/$REPO" --jq '.allow_auto_merge' 2>/dev/null || echo "unknown")"
if [ "$AUTO_MERGE" = "true" ]; then
    gate_pass "allow_auto_merge = true (Dependabot auto-merge works)"
elif [ "$AUTO_MERGE" = "unknown" ]; then
    gate_warn "allow_auto_merge" "Could not check (gh api error)"
else
    gate_warn "allow_auto_merge = $AUTO_MERGE (advisory; Dependabot auto-merge workflow cannot merge)" \
        "Owner-discretion. Triage Dependabot PRs first, then: gh api -X PATCH /repos/$REPO -f allow_auto_merge=true"
fi

# Gate 15: Open CodeQL error-severity alerts
echo "  [checking open CodeQL alerts...]"
ALERT_COUNT="$(gh api "/repos/$REPO/code-scanning/alerts?state=open&severity=error" \
    --jq 'length' 2>/dev/null || echo "unknown")"
if [[ ! "$ALERT_COUNT" =~ ^[0-9]+$ ]]; then
    gate_warn "CodeQL error-severity alerts" \
        "Could not fetch (gh api error; run: gh auth status)"
elif [ "$ALERT_COUNT" -eq 0 ]; then
    gate_pass "CodeQL error-severity alerts = 0"
else
    gate_fail "CodeQL error-severity alerts = 0" \
        "Found $ALERT_COUNT open error-severity alerts — triage before release"
fi

# Gate 23: Open Dependabot alerts (v0.2.75 P2a). Mirrors Gate 15's
# gh-api + severity-filter shape for the Dependabot alert surface.
# (Numbering: 19/20 are historically retired — see the seam comment
# above Gate 21 — so new gates take 23+.)
#
#   critical/high open alert  → hard FAIL, listing each alert.
#   medium/low open alert     → advisory WARN only (Gate-14 style).
#   gh api error / 403 / 404  → LOUD WARN, never a silent false PASS.
echo "  [checking open Dependabot alerts...]"
DEPBOT_LINES="$(gh api "/repos/$REPO/dependabot/alerts?state=open&per_page=100" \
    --paginate \
    --jq '.[] | [(.number|tostring), (.security_vulnerability.severity // .security_advisory.severity // "unknown"), .dependency.package.name, .dependency.manifest_path] | join("|")' \
    2>/dev/null)"
DEPBOT_RC=$?
if [ "$DEPBOT_RC" -ne 0 ]; then
    gate_warn "Dependabot open alerts (P2a)" \
        "LOUD ADVISORY — could not query /repos/$REPO/dependabot/alerts (gh exit $DEPBOT_RC). This is NOT a confirmation of zero alerts. Likely cause: token missing the security_events scope (classic PAT) or the 'Dependabot alerts' repo permission (fine-grained PAT). Fix: gh auth refresh -s security_events, then re-run this gate."
elif [ -z "$DEPBOT_LINES" ]; then
    gate_pass "Dependabot open alerts = 0"
else
    _dep_n_crit_high=0
    _dep_n_med_low=0
    while IFS='|' read -r _dep_num _dep_sev _dep_pkg _dep_manifest; do
        [ -z "$_dep_num" ] && continue
        case "$_dep_sev" in
            critical|high)
                _dep_n_crit_high=$((_dep_n_crit_high + 1))
                printf '  [dependabot] OPEN alert #%s severity=%s package=%s manifest=%s\n' \
                    "$_dep_num" "$_dep_sev" "$_dep_pkg" "$_dep_manifest"
                ;;
            *)
                _dep_n_med_low=$((_dep_n_med_low + 1))
                printf '  [dependabot] open (advisory) alert #%s severity=%s package=%s manifest=%s\n' \
                    "$_dep_num" "$_dep_sev" "$_dep_pkg" "$_dep_manifest"
                ;;
        esac
    done <<< "$DEPBOT_LINES"
    if [ "$_dep_n_crit_high" -gt 0 ]; then
        gate_fail "Dependabot open alerts (critical/high = 0)" \
            "$_dep_n_crit_high critical/high open alert(s) listed above. Remediation: fix the dependency, OR dismiss the alert WITH a dismissal reason AND an inline rationale comment next to the pin (see the transformers CVE-2026-4372 precedent in requirements.txt)."
    else
        gate_warn "Dependabot open alerts (medium/low only — advisory)" \
            "$_dep_n_med_low medium/low open alert(s) listed above. Triage before release."
    fi
fi

# Gate 25 (v0.2.75, advisory): secrets write-invariant sentence present in
# the canonical docs (doc-drift guard for the load-bearing contract line).
# Advisory-level by design — a docs rewording must not block a release,
# but the maintainer should notice if the invariant sentence vanished.
INVARIANT_SENTENCE="VCO never writes secret values into the project tree"
_inv_missing=""
for _inv_file in docs/VCT_SECRETS_PRIMITIVE.md templates/ORCHESTRATOR-CLAUDE.md.template; do
    if ! grep -qF "$INVARIANT_SENTENCE" "$_inv_file" 2>/dev/null; then
        _inv_missing="$_inv_missing $_inv_file"
    fi
done
if [ -z "$_inv_missing" ]; then
    gate_pass "Secrets write-invariant sentence present (docs + CLAUDE.md template)"
else
    gate_warn "Secrets write-invariant sentence (advisory)" \
        "Missing verbatim sentence '$INVARIANT_SENTENCE' in:$_inv_missing"
fi

# Gate 16: CHANGELOG has v$EXPECTED_VERSION entry.
# Match the Keep-a-Changelog heading shape: `## [0.2.X] - 2026-MM-DD`.
# Allow optional `v` prefix and optional surrounding brackets for flexibility.
# Use a regex escape on the version (dots are regex metachars) so a
# version "0.2.48" doesn't accidentally match "0.2.X" or "0X2X48".
CHANGELOG_VERSION_RE="$(printf '%s' "$EXPECTED_VERSION" | sed -E 's/\./\\./g')"
if grep -qE "^## \[?v?${CHANGELOG_VERSION_RE}\]?" CHANGELOG.md 2>/dev/null; then
    gate_pass "CHANGELOG.md has v$EXPECTED_VERSION section"
else
    gate_fail "CHANGELOG.md has v$EXPECTED_VERSION section" \
        "Add release notes before tagging"
fi

# Gate 17: No uncommitted changes to tracked files
echo "  [checking git status...]"
DIRTY="$(git status --porcelain 2>/dev/null)"
if [ -z "$DIRTY" ]; then
    gate_pass "Working tree clean (no uncommitted changes)"
else
    gate_fail "Working tree clean" \
        "Uncommitted changes present — commit or stash before tagging"
fi

# Gate 18: release.yml pre-release-gate job is present (structural).
if grep -q "pre-release-gate:" .github/workflows/release.yml 2>/dev/null; then
    gate_pass "release.yml has pre-release-gate job (structural)"
else
    gate_fail "release.yml has pre-release-gate job" \
        "pre-release-gate job not found in release.yml"
fi

# ── Gate numbering note (v0.2.75 P3) ─────────────────────────────────
# Gates 19/20 were retired historically and their numbers stay
# unassigned — old release logs reference them, and re-using the
# numbers would make those logs ambiguous. The sequence therefore
# jumps 18 → 21. New gates added in v0.2.75 took the next free
# numbers instead:
#   Gate 23 — open Dependabot alerts (Section 3, after Gate 15)
#   Gate 24 — Step22 access-matrix workflow green (Section 2)
#   Gate 25 — secrets write-invariant sentence doc-drift guard
#             (Section 3, before Gate 16; advisory)

# Gate 21: Pre-tag privacy check (scrubs operational private state from tracked tree).
if [ -x scripts/check-pre-tag-privacy.sh ]; then
    if bash scripts/check-pre-tag-privacy.sh > /tmp/preship-privacy.log 2>&1; then
        gate_pass "pre-tag privacy check (no contributor-name / hostname / private-path leaks)"
    else
        gate_fail "pre-tag privacy check" \
            "See /tmp/preship-privacy.log — private operational state leaked into tracked tree"
    fi
else
    gate_fail "pre-tag privacy check script present and executable" \
        "scripts/check-pre-tag-privacy.sh missing or not executable"
fi

# ── Gate 22: tri-OS install smoke green on main (v0.2.53 Track D, M-P1-8). ───
#
# The install-smoke-tri-os.yml workflow runs the full first-install.{sh,
# command,bat} flow against ubuntu-22.04, ubuntu-24.04, macos-15,
# windows-latest, and fedora-40 (matrix.target) using a fresh git clone
# — the same code path third-party users exercise. Per
# docs/INSTALL_ARCHITECTURE_v2.md §9.5 / §6 row M-P1-8 (Track D), no
# release tag may be pushed unless EVERY matrix entry of the most-recent
# completed run on main was successful within the last 24 hours.
#
# Implementation: query GitHub Actions REST API for the latest completed
# run, then check the per-job conclusion of all 5 matrix entries (the
# workflow uses `fail-fast: false` so each matrix leg has its own
# conclusion). A single failed leg → FAIL. The 24-hour window prevents
# stale-success masking.
#
# Freshness sources (v0.2.91 WP-G — there is NO cron any more; the daily
# 06:00 UTC schedule was deleted from the public repo 2026-07-23 and from
# the private mirror 2026-08-23, deliberately — see the header block of
# install-smoke-tri-os.yml): push-to-main runs and manual dispatch. That is
# the complete list. release.yml's `tri-os-smoke` job is NOT a freshness
# source for this gate: a `uses:`-called workflow runs inside the CALLER's
# run, so it never appears in the `gh run list --workflow
# install-smoke-tri-os.yml` query below — and this gate runs BEFORE the tag
# is pushed anyway, so that run does not exist yet. It blocks the release
# (build needs it); it cannot refresh this window.
#
# Branch semantics:
#   - latest completed run on main is NOT success  → FAIL (always was).
#   - success but older than 24 h                  → FAIL (v0.2.91
#     decision #13; was WARN). Without a cron, stale-green is now a
#     LIKELY state rather than the rare multi-day-outage artifact the old
#     comment assumed, and the house rule is that gates block. The fix is
#     free on the public repo: dispatch a fresh run (the message below
#     prints the exact command) and re-run this script.
#   - no completed run on main at all              → WARN. That is the
#     bootstrap case (the workflow just landed / retention aged every run
#     out), not a stale-signal case, so it must not block a first tag.
#
# Dry-run support: `--dry-run` flag prints the gh CLI invocation that
# would be made + exits with the WARN state, so the gate can be exercised
# at PR time without a fresh successful run existing yet. The flag is
# parsed from $1 if it's literally `--dry-run`; legacy
# `bash pre-ship-check.sh 0.2.53` argument shape still works because
# `--dry-run` would never be a valid version string.
TRI_OS_WORKFLOW="install-smoke-tri-os.yml"
TRI_OS_DRY_RUN=0
for _arg in "$@"; do
    [ "$_arg" = "--dry-run" ] && TRI_OS_DRY_RUN=1
done
if [ "$TRI_OS_DRY_RUN" -eq 1 ]; then
    gate_warn "tri-OS install smoke green on main (v0.2.53 M-P1-8)" \
        "--dry-run: would query: gh run list --repo $REPO --workflow $TRI_OS_WORKFLOW --branch main --status completed --limit 1"
else
    # Fetch the most-recent completed run on main: id, conclusion,
    # createdAt. createdAt is ISO 8601 UTC; we check it's within 24h.
    _tri_run_json="$(gh run list \
        --repo "$REPO" \
        --workflow "$TRI_OS_WORKFLOW" \
        --branch main \
        --status completed \
        --limit 1 \
        --json databaseId,conclusion,createdAt \
        --jq '.[0] // empty' 2>/dev/null || echo "")"
    if [ -z "$_tri_run_json" ]; then
        gate_warn "tri-OS install smoke green on main (v0.2.53 M-P1-8)" \
            "No completed run found on main for $TRI_OS_WORKFLOW yet (workflow may have just landed; let it run before tagging)"
    else
        _tri_conclusion="$(echo "$_tri_run_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("conclusion",""))' 2>/dev/null || echo "")"
        _tri_run_id="$(echo "$_tri_run_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("databaseId",""))' 2>/dev/null || echo "")"
        _tri_created="$(echo "$_tri_run_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("createdAt",""))' 2>/dev/null || echo "")"
        # Reject runs older than 24h — release-tagging against a stale
        # green is exactly the failure mode this gate is meant to catch.
        _tri_age_ok=1
        if [ -n "$_tri_created" ]; then
            _now_epoch="$(date -u +%s)"
            # macOS date doesn't grok -d; use python.
            _tri_age_ok="$(python3 - "$_tri_created" "$_now_epoch" <<'PY'
import sys, datetime
created_iso, now_epoch = sys.argv[1], int(sys.argv[2])
created = datetime.datetime.strptime(created_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
age_h = (now_epoch - int(created.timestamp())) / 3600
print(1 if age_h <= 24 else 0)
PY
)"
        fi
        if [ "$_tri_conclusion" != "success" ]; then
            gate_fail "tri-OS install smoke green on main (v0.2.53 M-P1-8)" \
                "Run $_tri_run_id concluded: $_tri_conclusion (expected: success). gh run view $_tri_run_id --repo $REPO"
        elif [ "$_tri_age_ok" != "1" ]; then
            # v0.2.91 decision #13: a stale green no longer SATISFIES this
            # gate. Was gate_warn until the daily cron was removed; with no
            # cron a >24h-old green is a likely state, not a rare outage
            # artifact, and a non-blocking gate on a likely state is not a gate.
            gate_fail "tri-OS install smoke green on main (v0.2.53 M-P1-8)" \
                "Last success ($_tri_run_id at $_tri_created) is older than 24h — a stale green does not satisfy this gate. Dispatch a fresh run (free on the public repo), let it finish, then re-run this script: gh workflow run $TRI_OS_WORKFLOW --repo $REPO --ref main"
        else
            # Verify every matrix leg in the run succeeded, not just the
            # overall conclusion. (The aggregated `conclusion` reflects
            # fail-fast=false semantics: even if one leg failed it can
            # show up as `failure`, which the check above catches — but
            # we double-check at the per-job level for defense in depth.)
            _tri_legs="$(gh run view "$_tri_run_id" \
                --repo "$REPO" \
                --json jobs \
                --jq '[.jobs[] | select(.name | startswith("install smoke ")) | {name, conclusion}]' 2>/dev/null || echo "[]")"
            _tri_n_legs="$(echo "$_tri_legs" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null || echo "0")"
            _tri_n_fail="$(echo "$_tri_legs" | python3 -c 'import json,sys; print(sum(1 for j in json.load(sys.stdin) if j.get("conclusion") != "success"))' 2>/dev/null || echo "0")"
            if [ "$_tri_n_legs" -lt 5 ]; then
                gate_warn "tri-OS install smoke green on main (v0.2.53 M-P1-8)" \
                    "Run $_tri_run_id has only $_tri_n_legs install-smoke matrix legs (expected 5: ubuntu-22.04, ubuntu-24.04, macos-15, windows-latest, fedora-40)"
            elif [ "$_tri_n_fail" -gt 0 ]; then
                gate_fail "tri-OS install smoke green on main (v0.2.53 M-P1-8)" \
                    "Run $_tri_run_id: $_tri_n_fail / $_tri_n_legs matrix legs failed. gh run view $_tri_run_id --repo $REPO"
            else
                gate_pass "tri-OS install smoke green on main (v0.2.53 M-P1-8): run $_tri_run_id, $_tri_n_legs/$_tri_n_legs matrix legs green within last 24h"
            fi
        fi
    fi
fi

echo ""

# ── Section 4: Version-pin consistency ───────────────────────────────────────
# v0.2.57: the pin-checking logic lives in ONE place — scripts/check-version-pins.sh
# (also run standalone by the CI `version-pins` job). We SOURCE it and call
# its `vcheck_run_pins` helper so CI and release-time use identical logic
# and can't drift. The sourced file defines VERSION_PIN_FILES +
# WORKSPACE_INHERITED_CRATES + vcheck_run_pins; sourcing it (not executing)
# is a no-op for output because its report block is guarded by
# `[ "${BASH_SOURCE[0]}" = "$0" ]`.
echo "--- Version-pin consistency (all files at v$EXPECTED_VERSION) ---"
# shellcheck source=scripts/check-version-pins.sh
. "$SCRIPT_DIR/check-version-pins.sh"
echo "  [checking ${#VERSION_PIN_FILES[@]} literal pins + ${#WORKSPACE_INHERITED_CRATES[@]} inherited crates at $EXPECTED_VERSION...]"

if vcheck_run_pins "$EXPECTED_VERSION"; then
    gate_pass "all version pins agree at $EXPECTED_VERSION (literals + [workspace.package] + ${#WORKSPACE_INHERITED_CRATES[@]} inherited crates)"
else
    gate_fail "version-pin / workspace-inheritance drift at $EXPECTED_VERSION" \
        "Run scripts/bump-version.sh $EXPECTED_VERSION. Offending: ${VCHECK_FAILURES[*]}"
fi

# Gate (no-deferred-fixes): [Unreleased] CHANGELOG block must be empty.
# The block heading is allowed to exist; what's not allowed is content
# between the heading and the first tagged version heading.
UNRELEASED_BODY="$(awk '/^## \[Unreleased\]/,/^## \[[0-9]/' CHANGELOG.md \
    | sed -E '/^## \[/d' \
    | sed -E '/^[[:space:]]*$/d')"
if [ -z "$UNRELEASED_BODY" ]; then
    gate_pass "CHANGELOG [Unreleased] block is empty (no-deferred-fixes rule)"
else
    gate_fail "CHANGELOG [Unreleased] block is empty (no-deferred-fixes rule)" \
        "Content found between [Unreleased] and the next tagged heading; move into the tagged block first"
fi

echo ""

# ── Section 5: live re-embed regression protection (V46-C) ───────────────────
# Structural gate carried forward from v0.2.46. Catches the v0.2.42-v0.2.45
# recurring re-embed bug by running the diff-gate code path against a real
# Weaviate (V46-B's live integration tests), not just unit tests with
# mocked _batch_query_weaviate_content_hashes. SKIPs cleanly when Weaviate
# is unreachable (CI without Weaviate). VCO_TEST_LIVE_WEAVIATE=1 is the
# suite's explicit live opt-in (tests/conftest.py): without it the pin holds.
LIVE_GATE_TEST="tests/test_v0246_v46b_live_ci10_diff_gate.py"
if [ -f "$LIVE_GATE_TEST" ]; then
    echo "--- Live re-embed regression protection (V46-C) ---"
    _WEAVIATE_PROBE_URL="${WEAVIATE_URL:-http://localhost:${WEAVIATE_PORT:-8081}}"
    if ! curl -sf "${_WEAVIATE_PROBE_URL}/v1/.well-known/ready" >/dev/null 2>&1; then
        gate_warn "Live re-embed regression protection (V46-C)" \
            "SKIP — Weaviate not reachable at ${_WEAVIATE_PROBE_URL}; only enforced when Weaviate is up. This gate MUST pass on the release machine before tagging."
    else
        if VCO_TEST_LIVE_WEAVIATE=1 "${_PYTEST_CMD[@]}" -q "$LIVE_GATE_TEST" \
                -k "V46BLiveDiffGateTest and three_rows_returns_three_entries" \
                > /tmp/preship-live-diff.log 2>&1; then
            gate_pass "live diff-gate fetches stored hashes correctly"
        else
            gate_fail "live diff-gate FAILED — re-embed regression detected" \
                "See /tmp/preship-live-diff.log. The v0.2.42-v0.2.45 recurring re-embed bug is back."
        fi

        if VCO_TEST_LIVE_WEAVIATE=1 "${_PYTEST_CMD[@]}" -q "$LIVE_GATE_TEST" \
                -k "V46BLivePruneTest and finds_and_deletes" \
                > /tmp/preship-live-prune.log 2>&1; then
            gate_pass "live prune deletes stale rows"
        else
            gate_fail "live prune FAILED — V0243-6 batch-delete bug is back" \
                "See /tmp/preship-live-prune.log."
        fi
    fi
    echo ""
fi

# ── Summary ──────────────────────────────────────────────────────────────────
echo "============================================================"
echo " SUMMARY"
echo "============================================================"
printf "  ${GREEN}PASS${RESET}: %d\n" "$pass_count"
printf "  ${YELLOW}WARN${RESET}: %d\n" "$warn_count"
printf "  ${RED}FAIL${RESET}: %d\n" "$fail_count"
echo ""

if [ "${#warnings[@]}" -gt 0 ]; then
    echo "Warnings:"
    for w in "${warnings[@]}"; do
        printf "  ${YELLOW}*${RESET} %s\n" "$w"
    done
    echo ""
fi

if [ "${#failures[@]}" -gt 0 ]; then
    echo "Failed gates:"
    for f in "${failures[@]}"; do
        printf "  ${RED}*${RESET} %s\n" "$f"
    done
    echo ""
    echo "Fix all failed gates before tagging v$EXPECTED_VERSION."
    exit 1
fi

echo "All gates PASSED. Safe to tag v$EXPECTED_VERSION."
exit 0
