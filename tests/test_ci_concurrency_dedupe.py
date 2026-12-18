# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — one CI run per commit, and the two post-rust CI checks share one job.

A branch with a PR open to main used to run every push+pull_request workflow
twice for the same commit: the concurrency group was keyed on `github.ref`,
which differs between the push (the branch) and the pull_request (the merge
ref), so the pair never collapsed. Keying on the commit makes the later run
replace the earlier duplicate. The triggers themselves are unchanged — the
ruleset on main requires the same check names.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"

# Every workflow that fires on push for a branch a PR can also be open from.
SHA_KEYED_WORKFLOWS = (
    "ci.yml",
    "installer-smoke.yml",
    "codeql.yml",
    "manifest-validate.yml",
    "native-local-models.yml",
)
SHA_KEYED_GROUP = "${{ github.workflow }}-${{ github.event.pull_request.head.sha || github.sha }}"


def _doc(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _triggers(doc: dict) -> dict:
    on = doc.get("on", doc.get(True))  # PyYAML reads a bare `on:` key as True
    if isinstance(on, str):
        return {on: {}}
    if isinstance(on, list):
        return {event: {} for event in on}
    return on or {}


def _workflow_names() -> list[str]:
    return sorted(p.name for p in WORKFLOWS.glob("*.yml"))


@pytest.mark.parametrize("name", SHA_KEYED_WORKFLOWS)
def test_push_and_pull_request_runs_of_one_commit_share_a_group(name: str) -> None:
    triggers = _triggers(_doc(name))
    assert {"push", "pull_request"} <= set(triggers), f"{name}: no longer a push + PR workflow"
    concurrency = _doc(name)["concurrency"]
    assert concurrency["group"] == SHA_KEYED_GROUP
    assert concurrency["cancel-in-progress"] is True


@pytest.mark.parametrize(
    "name, expected",
    [
        ("ci.yml", ["main", "release/**"]),
        ("codeql.yml", ["main", "release/**"]),
        ("manifest-validate.yml", ["main", "release/**"]),
        ("native-local-models.yml", ["release/**"]),
    ],
)
def test_push_triggers_are_unchanged(name: str, expected: list[str]) -> None:
    assert _triggers(_doc(name))["push"]["branches"] == expected


def test_installer_smoke_push_runs_on_main_only() -> None:
    doc = _doc("installer-smoke.yml")
    triggers = _triggers(doc)
    push, pr = triggers["push"], triggers["pull_request"]
    # Pre-fix the push trigger had no branch filter: every push to every PR
    # branch ran the full smoke suite beside the pull_request run.
    assert push["branches"] == ["main"]
    assert push["paths"] == pr["paths"], "the push and PR path filters must stay the same list"
    assert "branches" not in pr
    assert triggers["workflow_dispatch"] == {}


def test_the_ruleset_required_checks_keep_their_names() -> None:
    # ruleset 15644739 "enforce PR + tests on main" requires exactly these three.
    names = {job["name"] for job in _doc("ci.yml")["jobs"].values()}
    assert {"Python (pytest)", "Rust (cargo test --lib)", "Frontend (svelte-check)"} <= names


def test_no_tag_or_deploy_workflow_cancels_in_progress() -> None:
    offenders = []
    for name in _workflow_names():
        doc = _doc(name)
        if not isinstance(doc.get("concurrency"), dict):
            continue
        tag_pushed = "tags" in _triggers(doc).get("push", {}) or {}
        if tag_pushed and doc["concurrency"].get("cancel-in-progress") is True:
            offenders.append(name)
    assert offenders == []
    release = _doc("release.yml")
    assert "tags" in _triggers(release)["push"]
    assert not (isinstance(release.get("concurrency"), dict)
                and release["concurrency"].get("cancel-in-progress") is True)


def test_every_workflow_file_parses() -> None:
    names = _workflow_names()
    assert set(SHA_KEYED_WORKFLOWS) <= set(names)
    for name in names:
        assert isinstance(_doc(name).get("jobs"), dict), name


# --- the two post-rust checks share one job (one setup + build cycle) ---

LEAK_CHECK_STEPS = (
    "Resolve RUSTFLAGS for path remapping",
    "cargo build --release (no bundle)",
    "Verify no developer paths in release binary",
)
MANAGED_PATHS_STEP = "Run cross-language parse + diff"


def _post_build_steps() -> list[str]:
    job = _doc("ci.yml")["jobs"]["rust-post-build-checks"]
    assert job["needs"] == "rust", "don't waste the setup if cargo test failed"
    return [step.get("name") or step.get("uses") for step in job["steps"]]


def test_managed_paths_and_leak_check_run_as_steps_of_one_job() -> None:
    jobs = _doc("ci.yml")["jobs"]
    # The two standalone jobs are gone; their checks live on as steps.
    assert "managed-paths-cross-language" not in jobs
    assert "launcher-leak-check" not in jobs
    steps = _post_build_steps()
    assert MANAGED_PATHS_STEP in steps
    assert all(step in steps for step in LEAK_CHECK_STEPS)


def test_shared_setup_runs_once_and_precedes_both_checks() -> None:
    steps = _post_build_steps()
    setup = [
        "actions/checkout@v7",
        "dtolnay/rust-toolchain@stable",
        "Swatinem/rust-cache@v2",
        "actions/setup-python@v7",
        "Install Tauri Linux build deps",
    ]
    assert steps[: len(setup)] == setup
    for item in setup:
        assert steps.count(item) == 1, f"{item} runs more than once"


def test_managed_paths_runs_before_the_rustflags_remap_is_exported() -> None:
    # The remap lands in GITHUB_ENV for every LATER step; the managed-paths
    # debug-profile `cargo test` must run on the terms it always did.
    steps = _post_build_steps()
    assert steps.index(MANAGED_PATHS_STEP) < steps.index(LEAK_CHECK_STEPS[0])
    job = _doc("ci.yml")["jobs"]["rust-post-build-checks"]
    by_name = {step.get("name"): step for step in job["steps"] if step.get("name")}
    assert (by_name[MANAGED_PATHS_STEP]["run"]
            == "bash .github/scripts/check_managed_paths_cross_language.sh")
    assert "cargo build --release" in by_name[LEAK_CHECK_STEPS[1]]["run"]
    assert "Launcher leak-check passed." in by_name[LEAK_CHECK_STEPS[2]]["run"]
