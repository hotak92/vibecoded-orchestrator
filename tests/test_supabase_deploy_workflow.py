# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Static contract for the Supabase deploy workflow (v0.2.111 tag-race fix).

THE PROBLEM this guards:
  release.yml's `supabase-deploy` job `needs: commit-dist-binaries`, which
  pushes the binary-refresh commit to main and MOVES the release tag onto
  it. The job then ran a plain actions/checkout of the tag, which refused:
  "The ref 'refs/tags/v0.2.111' does not point to the expected commit"
  (release run 50231279629). The first real deploy applied nothing, and the
  only recovery was running the CLI by hand.

THE FIX:
  the steps live in .github/workflows/supabase-deploy.yml, a reusable
  workflow that takes the ref as an INPUT (release.yml passes github.sha)
  and is also manually dispatchable (ref=<tag>, dry_run first). These tests
  pin that wiring, the dry-run path and the one-at-a-time concurrency group.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS_DIR = Path(__file__).resolve().parents[1] / ".github" / "workflows"
RELEASE_YML = WORKFLOWS_DIR / "release.yml"
DEPLOY_YML = WORKFLOWS_DIR / "supabase-deploy.yml"
JOB_ID = "supabase-deploy"
CALLER_USES = "./.github/workflows/supabase-deploy.yml"
TOKEN_SECRET = "SUPABASE_ACCESS_TOKEN"  # vco-secret-scan: test-placeholder — a secret NAME, never a value


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that REFUSES duplicate mapping keys.

    PyYAML silently keeps the LAST of two same-key entries, so a copy-pasted
    `if:`/`with:`/`secrets:` block in a workflow would go unnoticed here and
    be decided by GitHub's own (different) parser.
    """


def _no_duplicate_keys(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False) -> dict:
    mapping: dict = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r} in workflow mapping", key_node.start_mark)
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicate_keys)


def _load(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)


def _on(doc: dict) -> dict:
    triggers = doc.get("on", doc.get(True))  # PyYAML reads a bare `on:` key as True
    assert isinstance(triggers, dict), "workflow has no trigger mapping"
    return triggers


def _steps(doc: dict) -> list[dict]:
    jobs = doc["jobs"]
    assert list(jobs) == [JOB_ID], "the deploy workflow owns exactly the one job"
    return jobs[JOB_ID]["steps"]


def _find(steps: list[dict], name: str) -> dict:
    matches = [s for s in steps if s.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}, found {len(matches)}"
    return matches[0]


# ── step-`if` evaluation ─────────────────────────────────────────────────
# Deliberately a closed vocabulary: an `if:` that uses any other context or
# function makes these tests FAIL rather than be guessed at, so a future
# edit must teach the evaluator what the new condition means.
_SUBSTITUTIONS = (
    (r"inputs\.dry_run\s*==\s*true\b", "_DRY"),
    (r"inputs\.dry_run\s*!=\s*true\b", "not _DRY"),
    (r"inputs\.dry_run\s*==\s*false\b", "not _DRY"),
    (r"!\s*inputs\.dry_run\b", "not _DRY"),
    (r"inputs\.dry_run\b", "_DRY"),
    (r"steps\.token_check\.outputs\.skip\s*!=\s*'true'", "not _SKIP"),
    (r"steps\.token_check\.outputs\.skip\s*==\s*'true'", "_SKIP"),
    (r"always\(\)", "True"),
)
_ALLOWED_AFTER = re.compile(r"^(?:\s|\(|\)|&&|\|\||!|not _DRY|_DRY|not _SKIP|_SKIP|True|False)+$")


def _runs(step: dict, *, dry_run: bool, skip: bool) -> bool:
    """Would `step` run for this dry_run / missing-token-skip combination?"""
    condition = step.get("if")
    if condition is None:
        return True
    expr = str(condition).strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2]
    for pattern, replacement in _SUBSTITUTIONS:
        expr = re.sub(pattern, replacement, expr)
    assert _ALLOWED_AFTER.match(expr), f"unevaluated step condition: {condition!r} -> {expr!r}"
    return bool(eval(expr.replace("&&", " and ").replace("||", " or ").replace("!", " not "),  # noqa: S307
                     {"__builtins__": {}}, {"_DRY": dry_run, "_SKIP": skip}))


def _deploy_commands(step: dict) -> str:
    """Every `supabase <...>` command line in a step's run script (comments dropped)."""
    script = "\n".join(line for line in str(step.get("run", "")).splitlines()
                       if not line.lstrip().startswith("#"))
    return script


def _is_dry_run_step(step: dict) -> bool:
    return _runs(step, dry_run=True, skip=False) and not _runs(step, dry_run=False, skip=False)


# ── the reusable workflow ────────────────────────────────────────────────

def test_deploy_workflow_has_call_and_dispatch_triggers_with_ref_and_dry_run() -> None:
    triggers = _on(_load(DEPLOY_YML))
    assert set(triggers) == {"workflow_call", "workflow_dispatch"}
    for trigger, dry_run_default in (("workflow_call", False), ("workflow_dispatch", True)):
        inputs = triggers[trigger]["inputs"]
        assert inputs["ref"]["type"] == "string", trigger
        assert inputs["ref"]["required"] is True, trigger
        assert inputs["dry_run"]["type"] == "boolean", trigger
        # a manual run previews first; the release call deploys for real
        assert inputs["dry_run"]["default"] is dry_run_default, trigger


def test_deploy_workflow_declares_the_token_secret_and_uses_only_declared_secrets() -> None:
    doc = _load(DEPLOY_YML)
    declared = _on(doc)["workflow_call"].get("secrets") or {}
    assert declared.get(TOKEN_SECRET, {}).get("required") is True
    used = set(re.findall(r"\$\{\{\s*secrets\.(\w+)", DEPLOY_YML.read_text(encoding="utf-8")))
    # An undeclared secret arrives EMPTY in a called workflow and the token
    # check would soft-skip with a green job (the v0.2.110 failure mode).
    assert used == {TOKEN_SECRET}
    assert used <= set(declared)


def test_deploy_workflow_checkout_uses_the_ref_input() -> None:
    checkouts = [s for s in _steps(_load(DEPLOY_YML)) if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert checkouts, "the deploy workflow must check out the code it deploys"
    for checkout in checkouts:
        # Never the default ref: under release.yml the tag has been moved
        # onto the binary-refresh commit by the time this job runs.
        assert checkout["with"]["ref"] == "${{ inputs.ref }}"


def test_concurrency_group_is_present_and_never_cancels_in_progress() -> None:
    concurrency = _load(DEPLOY_YML)["concurrency"]
    assert concurrency["group"], "two deploys must never overlap"
    assert concurrency["cancel-in-progress"] is False
    # A constant group: under workflow_call github.* resolves to the CALLER,
    # which would put a manual recovery run beside, not behind, a release run.
    assert "${{" not in str(concurrency["group"])


def test_real_deploy_steps_run_only_when_not_dry_run() -> None:
    steps = _steps(_load(DEPLOY_YML))
    deploy = _find(steps, "Deploy edge functions")
    migrate = _find(steps, "Apply migrations")
    for step in (deploy, migrate):
        assert "supabase functions deploy " in _deploy_commands(step) or "supabase db push" in _deploy_commands(step)
        assert _runs(step, dry_run=False, skip=False)
        assert not _runs(step, dry_run=True, skip=False), f"{step['name']!r} must not run in a dry run"
        assert not _runs(step, dry_run=False, skip=True), f"{step['name']!r} must not run without the token"
    assert "supabase functions deploy " in _deploy_commands(deploy)
    assert "supabase db push --remote --include-all" in _deploy_commands(migrate)
    assert "--dry-run" not in _deploy_commands(migrate)


def test_dry_run_path_deploys_no_function_and_pushes_nothing() -> None:
    steps = _steps(_load(DEPLOY_YML))
    running = [s for s in steps if _runs(s, dry_run=True, skip=False)]
    names = [s.get("name") or s.get("uses") for s in running]
    assert names, "a dry run with the token set must do something"
    for step in running:
        script = _deploy_commands(step)
        label = step.get("name") or step.get("uses")
        assert "functions deploy" not in script, f"dry run deploys an edge function: {label}"
        for command in re.findall(r"supabase db push[^\n]*", script):
            assert "--dry-run" in command, f"dry run applies migrations: {label}: {command}"

    # … and it is a real preview: the migrations dry-run runs and the
    # functions that would be deployed are listed.
    preview = [s for s in running if "supabase db push --remote --include-all --dry-run" in _deploy_commands(s)]
    assert len(preview) == 1, names
    listing = [s for s in running if "WOULD be deployed" in str(s.get("run", ""))]
    assert len(listing) == 1, names
    for step in preview + listing:
        assert _is_dry_run_step(step)
        assert not _runs(step, dry_run=False, skip=False)


    # The dry run still links the project (the preview must be against the
    # real project) and says plainly that nothing was applied.
    assert _runs(_find(steps, "Link Supabase project"), dry_run=True, skip=False)
    summary = str(_find(steps, "Summary")["run"])
    assert _runs(_find(steps, "Summary"), dry_run=True, skip=False)
    assert "NOTHING was applied" in summary

    # No third-party action may deploy on the dry-run path.
    for step in running:
        uses = str(step.get("uses", ""))
        assert uses.startswith(("actions/checkout@", "supabase/setup-cli@")) or not uses, uses


# ── release.yml as the caller ────────────────────────────────────────────

def test_release_calls_the_reusable_deploy_with_the_run_commit() -> None:
    job = _load(RELEASE_YML)["jobs"][JOB_ID]
    assert job["name"] == "Deploy Supabase edge functions + migrations"
    assert job["uses"] == CALLER_USES
    assert job["needs"] == ["build", "commit-dist-binaries"]
    assert job["with"] == {"ref": "${{ github.sha }}", "dry_run": False}
    # github.sha is the commit the tag pointed to when the run started — NOT
    # github.ref, the tag commit-dist-binaries has moved by now.
    assert "steps" not in job, "a `uses:` job cannot carry steps"
    assert job["secrets"] == {TOKEN_SECRET: "${{ secrets.SUPABASE_ACCESS_TOKEN }}"}


def test_release_deploy_job_keeps_its_gating() -> None:
    condition = _load(RELEASE_YML)["jobs"][JOB_ID]["if"]
    for clause in ("startsWith(github.ref, 'refs/tags/v')",
                   "github.event_name == 'workflow_dispatch'",
                   "github.event.inputs.skip_dist_commit != 'true'",
                   "github.event.inputs.skip_supabase_deploy != 'true'"):
        assert clause in condition, clause


def test_release_workflow_no_longer_inlines_the_deploy_steps() -> None:
    text = RELEASE_YML.read_text(encoding="utf-8")
    assert "supabase functions deploy" not in text
    assert "supabase db push --include-all\n" not in text


def test_every_db_push_targets_the_linked_remote_and_the_cli_is_pinned() -> None:
    """Supabase CLI 3.x defaults `db push` to the LOCAL stack (127.0.0.1:54322);
    the unpinned `latest` CLI silently retargeted the v0.2.111 deploy there
    (2026-12-18). Every executed `db push` must pass `--remote`, and the CLI
    version must be a pinned release, never `latest`."""
    doc = _load(DEPLOY_YML)
    steps = next(iter(doc["jobs"].values()))["steps"]
    pushes = [line.strip() for step in steps for line in str(step.get("run", "")).splitlines()
              if "supabase db push" in line and not line.strip().startswith(("#", "echo"))]
    assert len(pushes) == 2, pushes
    assert all("--remote" in line for line in pushes), pushes
    setup = next(step for step in steps if "supabase/setup-cli" in str(step.get("uses", "")))
    version = str((setup.get("with") or {}).get("version", ""))
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version


def test_real_commands_confirm_non_interactively_and_the_dry_run_never_does() -> None:
    """CLI 3.x refuses a production deploy without interactive confirmation when
    stdout is not a terminal (first real v0.2.111 run: all 8 functions refused,
    "Nothing was changed"). The real `functions deploy` and `db push` pass
    `--yes`; the dry-run preview must not."""
    doc = _load(DEPLOY_YML)
    steps = next(iter(doc["jobs"].values()))["steps"]
    lines = [line.strip() for step in steps for line in str(step.get("run", "")).splitlines()
             if line.strip().startswith(("if supabase", "if ! supabase", "supabase "))]
    deploys = [line for line in lines if "supabase functions deploy" in line]
    real_push = [line for line in lines if "supabase db push" in line and "--dry-run" not in line]
    dry_push = [line for line in lines if "supabase db push" in line and "--dry-run" in line]
    assert deploys and real_push and dry_push, lines
    assert all("--yes" in line for line in deploys + real_push), deploys + real_push
    assert not any("--yes" in line for line in dry_push), dry_push
