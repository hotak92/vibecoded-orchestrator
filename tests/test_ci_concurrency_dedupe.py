# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — one CI run per branch commit, and the two post-rust CI checks share one job.

A branch with a PR open to main used to run every push+pull_request workflow
twice for the same commit: the concurrency group was keyed on `github.ref`,
which differs between the push (the branch) and the pull_request (the merge
ref), so the pair never collapsed. Keying on the BRANCH (`github.head_ref`
on a PR, `github.ref_name` on a push) collapses the pair and still lets a
newer commit replace the older commit's runs. Scheduled and dispatched runs
get their own group, so they never cancel an automatic run or get cancelled
by one. The triggers themselves are unchanged — the ruleset on main requires
the same check names.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"

# Every workflow that fires on push for a branch a PR can also be open from.
BRANCH_KEYED_WORKFLOWS = (
    "ci.yml",
    "installer-smoke.yml",
    "codeql.yml",
    "manifest-validate.yml",
    "native-local-models.yml",
)
# The branch key: a PR's head branch, else the pushed branch name.
BRANCH_KEY = "${{ github.head_ref || github.ref_name }}"
BRANCH_KEYED_GROUP = "${{ github.workflow }}-" + BRANCH_KEY

# Workflows that also run on a non-push/PR event. Those events must get their
# own group: GitHub reads cancel-in-progress from the INCOMING run, so a
# flag-only exclusion would still let a later push cancel a scheduled or
# dispatched run in progress.
OTHER_EVENT_WORKFLOWS = {
    "codeql.yml": "schedule",
    "installer-smoke.yml": "workflow_dispatch",
    "native-local-models.yml": "workflow_dispatch",
}
OWN_GROUP_EVENT_GUARD = (
    "${{ github.workflow }}-${{ github.event_name != 'push' && github.event_name != 'pull_request' "
    "&& github.event_name || (github.head_ref || github.ref_name) }}"
)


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


@pytest.mark.parametrize("name", BRANCH_KEYED_WORKFLOWS)
def test_push_and_pull_request_runs_of_one_branch_share_a_group(name: str) -> None:
    triggers = _triggers(_doc(name))
    assert {"push", "pull_request"} <= set(triggers), f"{name}: no longer a push + PR workflow"
    concurrency = _doc(name)["concurrency"]
    if name in OTHER_EVENT_WORKFLOWS:
        assert concurrency["group"] == OWN_GROUP_EVENT_GUARD
    else:
        assert concurrency["group"] == BRANCH_KEYED_GROUP
    assert concurrency["cancel-in-progress"] is True


def _simulate_group(workflow: str, group_expr: str, event: str, branch: str) -> str:
    """Evaluate a group expression the way GitHub would for a simple event."""
    if group_expr == BRANCH_KEYED_GROUP:
        return f"{workflow}-{branch}"
    assert group_expr == OWN_GROUP_EVENT_GUARD, group_expr
    own_event = event not in ("push", "pull_request")
    return f"{workflow}-{event if own_event else branch}"


@pytest.mark.parametrize("name", BRANCH_KEYED_WORKFLOWS)
def test_same_branch_collapses_and_newer_commit_replaces_older(name: str) -> None:
    """Push of commit A, PR of commit A, push of commit B on one branch: one group."""
    group = _doc(name)["concurrency"]["group"]
    push_a = _simulate_group("CI", group, "push", "release/v0.2.111")
    pr_a = _simulate_group("CI", group, "pull_request", "release/v0.2.111")
    push_b = _simulate_group("CI", group, "push", "release/v0.2.111")
    assert push_a == pr_a == push_b == "CI-release/v0.2.111"
    # A different branch never cancels this one's runs.
    assert _simulate_group("CI", group, "push", "main") != push_a


@pytest.mark.parametrize("name, event", sorted(OTHER_EVENT_WORKFLOWS.items()))
def test_scheduled_and_dispatched_runs_never_share_a_group_with_push_or_pr(
    name: str, event: str
) -> None:
    assert event in _triggers(_doc(name)), f"{name} no longer runs on {event}"
    group = _doc(name)["concurrency"]["group"]
    own = _simulate_group("CI", group, event, "main")
    assert own == f"CI-{event}"
    for other_event in ("push", "pull_request"):
        for branch in ("main", "release/v0.2.111"):
            assert own != _simulate_group("CI", group, other_event, branch)


@pytest.mark.parametrize("name", BRANCH_KEYED_WORKFLOWS)
def test_only_push_and_pr_events_exist_outside_the_guarded_workflows(name: str) -> None:
    """A new trigger must come with a decision: add it to OTHER_EVENT_WORKFLOWS."""
    extra = set(_triggers(_doc(name))) - {"push", "pull_request"}
    assert extra == ({OTHER_EVENT_WORKFLOWS[name]} if name in OTHER_EVENT_WORKFLOWS else set())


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
    assert set(BRANCH_KEYED_WORKFLOWS) <= set(names)
    for name in names:
        assert isinstance(_doc(name).get("jobs"), dict), name


# --- the two post-rust checks share one job (one setup + build cycle) ---

LEAK_CHECK_STEPS = (
    "Resolve RUSTFLAGS for path remapping",
    "cargo build --release (no bundle)",
    "Verify no developer paths in release binary",
)
MANAGED_PATHS_STEP = "Run cross-language parse + diff"


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader whose mappings refuse a repeated key instead of keeping the last."""


def _construct_unique_mapping(loader: yaml.SafeLoader, node: yaml.Node) -> dict:
    mapping: dict = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if key in mapping:
            raise ValueError(
                f"duplicate key {key!r} (line {key_node.start_mark.line + 1} "
                f"repeats line {node.value[0][0].start_mark.line + 1}+)"
            )
        mapping[key] = loader.construct_object(value_node)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


@pytest.mark.parametrize("name", _workflow_names())
def test_no_workflow_repeats_a_mapping_key(name: str) -> None:
    """yaml.safe_load keeps the LAST duplicate silently; GitHub would not.

    The first cut of the merged job shipped two `steps:` keys and every
    parse-based test stayed green on the surviving one.
    """
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    strict = yaml.load(text, Loader=_UniqueKeyLoader)
    assert strict == yaml.safe_load(text), "the strict load must not change the document"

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


LEAK_STEP_IF = "${{ !cancelled() && steps.setup.outcome == 'success' }}"


def _post_build_steps_by_name() -> dict:
    job = _doc("ci.yml")["jobs"]["rust-post-build-checks"]
    return {step.get("name") or step.get("uses"): step for step in job["steps"]}


def test_a_red_managed_paths_step_does_not_hide_the_leak_result() -> None:
    steps = _post_build_steps_by_name()
    # The shared setup's last step is the only thing the leak-check steps
    # depend on. The condition replaces the implicit success() default, so a
    # failed managed-paths step no longer skips them; that failed step still
    # fails the job.
    setup_id = steps["Install Tauri Linux build deps"]["id"]
    assert setup_id == "setup"
    for step in LEAK_CHECK_STEPS:
        assert steps[step]["if"] == LEAK_STEP_IF, step
    assert "if" not in steps[MANAGED_PATHS_STEP]
    assert all("if" not in steps[item] for item in (
        "actions/checkout@v7", "dtolnay/rust-toolchain@stable", "Swatinem/rust-cache@v2",
        "actions/setup-python@v7", "Install Tauri Linux build deps"))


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
