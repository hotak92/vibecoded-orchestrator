# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — one CI run per repo+branch commit, and the two post-rust CI checks share one job.

A branch with a PR open to main used to run every push+pull_request workflow
twice for the same commit: the concurrency group was keyed on `github.ref`,
which differs between the push (the branch) and the pull_request (the merge
ref), so the pair never collapsed. Keying on the REPO + BRANCH (the PR's head
repository + `github.head_ref`, a push's `github.repository` + `ref_name`)
collapses the pair, still lets a newer commit replace the older commit's runs,
and keeps fork PRs out of every other repo's group. Scheduled and dispatched
runs get a group of their own per run, so they never cancel an automatic run
or get cancelled by one. The only trigger this cycle changed on purpose is
installer-smoke's push (now main-only); the ruleset on main requires the same
check names throughout.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"

# Every workflow that fires on push for a branch a PR can also be open from.
# All five share ONE group expression (NAMESPACED_GROUP below).
NAMESPACED_WORKFLOWS = (
    "ci.yml",
    "installer-smoke.yml",
    "codeql.yml",
    "manifest-validate.yml",
    "native-local-models.yml",
)
NAMESPACED_GROUP = (
    "${{ github.workflow }}-"
    "${{ (github.event_name == 'push' || github.event_name == 'pull_request') "
    "&& format('branch-{0}-{1}', github.event.pull_request.head.repo.full_name || github.repository, "
    "github.head_ref || github.ref_name) "
    "|| format('event-{0}-{1}', github.event_name, github.run_id) }}"
)
# Workflows that also run on a non-push/PR event.
OTHER_EVENT_WORKFLOWS = {
    "codeql.yml": {"schedule"},
    "installer-smoke.yml": {"workflow_dispatch"},
    "native-local-models.yml": {"workflow_dispatch"},
}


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


# --- a small evaluator for the ONE group expression the workflows use ---
#
# It reads the group text out of the workflow file, so a collision test below
# exercises what CI runs, not a copy of it. Grammar it accepts (and asserts):
#   ${{ github.workflow }}-<EXPR> }}          EXPR = <cond> && <term> || <term>
#   <cond>  = ( PATH == 'lit' || PATH == 'lit' )
#   <term>  = format('<lit with {n}>', ARG, ARG)   ARG = PATH || PATH
#   PATH    = dotted `github.…` lookup; a missing segment is the empty string
# GitHub semantics modelled: `&&`/`||` return operand values, '' is falsy.

_PREFIX = "${{ github.workflow }}-${{ "
_SUFFIX = " }}"


def _split_top(text: str, sep: str) -> list[str]:
    """Split on `sep` at depth 0 (outside parentheses and single quotes)."""
    parts, depth, quote, current = [], 0, False, []
    i = 0
    while i < len(text):
        two = text[i:i + len(sep)]
        if not quote and depth == 0 and two == sep:
            parts.append("".join(current))
            current = []
            i += len(sep)
            continue
        ch = text[i]
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
        current.append(ch)
        i += 1
    parts.append("".join(current))
    return [part.strip() for part in parts]


def _lookup(ctx: dict, path: str) -> object:
    value: object = ctx
    for segment in path.split("."):
        if isinstance(value, dict) and segment in value:
            value = value[segment]
        else:
            return ""
    return value


def _eval_path_or(text: str, ctx: dict) -> str:
    for part in _split_top(text, "||"):
        value = _lookup(ctx, part)
        if value:
            return str(value)
    return ""


def _eval_term(text: str, ctx: dict) -> str:
    match = re.fullmatch(r"format\('([^']*)', (.*)\)", text, re.S)
    assert match, f"unsupported term: {text!r}"
    args = [_eval_path_or(arg, ctx) for arg in _split_top(match.group(2), ",")]
    return match.group(1).format(*args)


_COMPARE = re.compile(r"(github\.[\w.]+) == '([^']*)'")


def _group(group_expr: str, ctx: dict) -> str:
    assert group_expr == NAMESPACED_GROUP, "the five workflows share one expression shape"
    assert group_expr.startswith(_PREFIX) and group_expr.endswith(_SUFFIX)
    left, right = _split_top(group_expr[len(_PREFIX):-len(_SUFFIX)], "||")
    cond, term_if = _split_top(left, "&&")
    assert cond.startswith("(") and cond.endswith(")")
    automatic = False
    for side in _split_top(cond[1:-1], "||"):
        path, literal = _COMPARE.fullmatch(side).groups()
        automatic = automatic or _lookup(ctx, path) == literal
    return _eval_term(term_if, ctx) if automatic else _eval_term(right, ctx)


def _full_group(name: str, ctx: dict) -> str:
    return _lookup(ctx, "github.workflow") + "-" + _group(_doc(name)["concurrency"]["group"], ctx)


# GitHub-shaped contexts. `github.event.pull_request` exists on pull_request
# events only; on every other event the lookup below yields ''.
UPSTREAM = "hotak92/vibecoded-orchestrator"


def _push(branch: str, run_id: int = 1) -> dict:
    return {"github": {
        "workflow": "CI", "event_name": "push", "repository": UPSTREAM, "run_id": run_id,
        "event": {}, "head_ref": "", "ref_name": branch,
    }}


def _pr(head_repo: str, head_branch: str, number: int = 7) -> dict:
    return {"github": {
        "workflow": "CI", "event_name": "pull_request", "repository": UPSTREAM, "run_id": number,
        "event": {"pull_request": {"head": {"repo": {"full_name": head_repo}, "ref": head_branch}}},
        "head_ref": head_branch, "ref_name": f"{number}/merge",
    }}


def _other(event: str, branch: str = "main", run_id: int = 11) -> dict:
    return {"github": {
        "workflow": "CI", "event_name": event, "repository": UPSTREAM, "run_id": run_id,
        "event": {}, "head_ref": "", "ref_name": branch,
    }}


@pytest.mark.parametrize("name", NAMESPACED_WORKFLOWS)
def test_push_and_pull_request_runs_share_one_namespaced_group(name: str) -> None:
    triggers = _triggers(_doc(name))
    assert {"push", "pull_request"} <= set(triggers), f"{name}: no longer a push + PR workflow"
    concurrency = _doc(name)["concurrency"]
    assert concurrency["group"] == NAMESPACED_GROUP
    assert concurrency["cancel-in-progress"] is True


@pytest.mark.parametrize("name", NAMESPACED_WORKFLOWS)
def test_same_repo_push_and_pr_of_one_branch_collapse(name: str) -> None:
    """Push of commit A, PR of commit A, push of commit B on one branch: one group."""
    push_a = _full_group(name, _push("release/v0.2.111"))
    pr_a = _full_group(name, _pr(UPSTREAM, "release/v0.2.111"))
    push_b = _full_group(name, _push("release/v0.2.111"))
    assert push_a == pr_a == push_b == f"CI-branch-{UPSTREAM}-release/v0.2.111"
    # Another branch of the same repo never cancels this one's runs.
    assert _full_group(name, _push("main")) != push_a


@pytest.mark.parametrize("name", NAMESPACED_WORKFLOWS)
def test_a_push_has_no_pull_request_head_repo_so_it_falls_back(name: str) -> None:
    push = _push("main")
    assert _lookup(push, "github.event.pull_request.head.repo.full_name") == ""
    assert _full_group(name, push) == f"CI-branch-{UPSTREAM}-main"


@pytest.mark.parametrize("name", NAMESPACED_WORKFLOWS)
def test_a_branch_named_like_an_event_never_lands_in_an_event_group(name: str) -> None:
    """MED-1: a PR from a branch called `schedule` is not the weekly CodeQL run."""
    for branch in ("schedule", "workflow_dispatch", "event-schedule", "event-schedule-1"):
        pr = _full_group(name, _pr(UPSTREAM, branch))
        push = _full_group(name, _push(branch))
        assert pr.startswith(f"CI-branch-{UPSTREAM}-") and push == pr
        for event in ("schedule", "workflow_dispatch"):
            for run_id in (1, 999):
                assert pr != _full_group(name, _other(event, run_id=run_id))


@pytest.mark.parametrize("name", NAMESPACED_WORKFLOWS)
def test_a_fork_pr_named_main_never_shares_the_upstream_main_group(name: str) -> None:
    """MED-2: a fork's head branch `main` is not an upstream push to main."""
    upstream_push = _full_group(name, _push("main"))
    upstream_pr = _full_group(name, _pr(UPSTREAM, "main"))
    assert upstream_push == upstream_pr
    for fork in ("someone/vibecoded-orchestrator", "other/fork"):
        fork_pr = _full_group(name, _pr(fork, "main"))
        assert fork_pr == f"CI-branch-{fork}-main" != upstream_push


@pytest.mark.parametrize("name", NAMESPACED_WORKFLOWS)
def test_two_forks_same_branch_name_do_not_share_a_group(name: str) -> None:
    first = _full_group(name, _pr("alice/vibecoded-orchestrator", "patch-1", number=1))
    second = _full_group(name, _pr("bob/vibecoded-orchestrator", "patch-1", number=2))
    assert first != second
    # The same fork, same branch, two PRs is still one branch: one group.
    assert first == _full_group(name, _pr("alice/vibecoded-orchestrator", "patch-1", number=3))


@pytest.mark.parametrize("name, events", sorted(OTHER_EVENT_WORKFLOWS.items()))
def test_scheduled_and_dispatched_runs_never_cancel_or_get_cancelled(
    name: str, events: set[str]
) -> None:
    assert events <= set(_triggers(_doc(name))), f"{name} no longer runs on {events}"
    automatic = [_full_group(name, ctx) for ctx in (
        _push("main"), _push("release/v0.2.111"), _pr(UPSTREAM, "main"), _pr("fork/x", "schedule"),
    )]
    for event in sorted(events):
        # Two runs of one event, plus one dispatched onto a branch called `schedule`.
        own = [_full_group(name, _other(event, branch, run_id))
               for run_id, branch in ((11, "main"), (12, "main"), (13, "schedule"))]
        assert own[0] == f"CI-event-{event}-11"
        assert len(set(own)) == len(own), "one group per run: no run of this event cancels another"
        assert not set(own) & set(automatic)


@pytest.mark.parametrize("name", NAMESPACED_WORKFLOWS)
def test_only_push_and_pr_events_exist_outside_the_guarded_workflows(name: str) -> None:
    """A new trigger must come with a decision: add it to OTHER_EVENT_WORKFLOWS."""
    extra = set(_triggers(_doc(name))) - {"push", "pull_request"}
    assert extra == OTHER_EVENT_WORKFLOWS.get(name, set())


def test_workflow_call_targets_keep_their_caller_aware_groups() -> None:
    """install-smoke-* are called by release.yml: not push+PR, not touched here."""
    assert {"workflow_call"} <= set(_triggers(_doc("install-smoke-tri-os.yml")))
    assert {"workflow_call"} <= set(_triggers(_doc("install-smoke-release-zip.yml")))
    groups = {name: _doc(name)["concurrency"]["group"] for name in
              ("install-smoke-tri-os.yml", "install-smoke-release-zip.yml")}
    assert groups == {
        "install-smoke-tri-os.yml": "${{ github.workflow }}-${{ github.ref }}",
        "install-smoke-release-zip.yml": "${{ github.workflow }}-${{ github.ref }}-release-zip",
    }
    callers = [p.name for p in WORKFLOWS.glob("*.yml") if "uses: ./.github/workflows/" in p.read_text(encoding="utf-8")]
    assert callers == ["release.yml"]
    assert "concurrency" not in _doc("release.yml")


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
    assert set(NAMESPACED_WORKFLOWS) <= set(names)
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
