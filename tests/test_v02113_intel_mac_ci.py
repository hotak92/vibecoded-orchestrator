# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: the Intel Mac release leg can never hold back the others.

These read the workflow files: what GitHub does with them is seen on the first
run only. The one property that matters is structural — no job of release.yml
depends on the Intel jobs, and the Intel build itself writes nowhere.
"""
from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
INTEL_JOBS = {"build-macos-x64", "publish-macos-x64"}


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _needs(job: dict) -> set[str]:
    needs = job.get("needs") or []
    return {needs} if isinstance(needs, str) else set(needs)


def test_no_other_release_job_depends_on_the_intel_jobs():
    jobs = _load("release.yml")["jobs"]
    assert INTEL_JOBS <= set(jobs)
    dependents = {n for n, j in jobs.items() if n not in INTEL_JOBS and _needs(j) & INTEL_JOBS}
    assert dependents == set()


def test_the_intel_zip_joins_a_release_only_after_the_other_platforms():
    jobs = _load("release.yml")["jobs"]
    publish = jobs["publish-macos-x64"]
    assert _needs(publish) == {"build", "build-macos-x64"}
    assert "needs.build.result == 'success'" in publish["if"]
    assert "startsWith(github.ref, 'refs/tags/v')" in publish["if"]
    assert publish["continue-on-error"] is True
    # Same gates as the main build, and no-op on the re-pointed tag run.
    intel = jobs["build-macos-x64"]
    assert _needs(intel) == _needs(jobs["build"])
    assert intel["if"] == jobs["build"]["if"]


def test_the_intel_build_cannot_write_to_the_release_or_the_repo():
    doc = _load("build-macos-x64.yml")
    assert doc["permissions"] == {"contents": "read"}
    build = doc["jobs"]["build"]
    assert "permissions" not in build
    assert build["continue-on-error"] == "${{ inputs.best_effort == true }}"
    used = {str(s.get("uses", "")).split("@")[0] for s in build["steps"]}
    assert "softprops/action-gh-release" not in used


def test_built_is_only_claimed_after_the_install_from_the_zip():
    steps = _load("build-macos-x64.yml")["jobs"]["build"]["steps"]
    names = [s.get("name", "") for s in steps]
    install = names.index("Install from the zip (first-install.command)")
    assert install < names.index("Upload the archive") < names.index("Mark the zip as usable")


def test_the_dist_commit_never_carries_the_intel_binaries():
    """launcher/dist/macos-x64/ is git-ignored; the job that commits the
    others must not learn about it."""
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    commit_job = text[text.index("\n  commit-dist-binaries:\n"):]
    assert "macos-x64" not in commit_job


def test_both_intel_workflows_use_the_standard_runner_label():
    for name, job in (("intel-mac.yml", "intel"), ("build-macos-x64.yml", "build")):
        assert _load(name)["jobs"][job]["runs-on"] == "macos-15-intel"
